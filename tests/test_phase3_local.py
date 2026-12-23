"""Zero-billing local verification tests for Phase 3 enterprise modules."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from a2a.types import AgentCard
from google.protobuf.json_format import ParseDict
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from phase3_enterprise.a2a_server import GuogleStoreA2AExecutor, create_a2a_asgi_app
from phase3_enterprise.action_subgraph import (
    APPROVER_ROLES_BY_ACTION,
    SETTLEMENT_HOLD_MAX_KRW,
    VIP_COUPON_MAX_KRW,
    ActionProposalStore,
    ActionStatus,
    ActionType,
    build_hitl_action_graph,
    propose_settlement_hold,
    propose_vip_coupon,
)
from phase3_enterprise.local_graph_engine import DEFAULT_CSV_DIR, LocalSupplyGraphEngine

REPO_ROOT = Path(__file__).resolve().parent.parent
PHASE3_DIR = REPO_ROOT / "phase3_enterprise"
TRUTH_PATH = REPO_ROOT / "generated" / "expected_ground_truth.json"


def _load_ground_truth() -> dict[str, Any]:
    return json.loads(TRUTH_PATH.read_text(encoding="utf-8"))


def test_local_graph_blast_radius_matches_ground_truth() -> None:
    truth = _load_ground_truth()["blast_radius_aug_2026"]
    engine = LocalSupplyGraphEngine.from_csv_dir(DEFAULT_CSV_DIR)
    report = engine.run_blast_radius()

    assert report.defective_sku_ids == [truth["defective_sku_id"]]
    assert report.defective_oem_supplier_ids == [truth["defective_oem_supplier_id"]]
    assert report.root_holding_supplier_ids == [truth["root_holding_supplier_id"]]
    assert report.upward_paths == [["SUP-OEM-01", "SUP-SUB-01", "SUP-HOLD-01"]]
    assert report.shared_component_ids == ["COMP-BATT-L9"]
    assert report.sibling_supplier_ids == ["SUP-OEM-03", "SUP-SUB-02"]
    assert report.affected_sibling_sku_ids == ["SKU-LIV-001", "SKU-LIV-002"]
    assert report.shared_component_affected_sku_ids == ["SKU-LIV-001", "SKU-LIV-002"]
    assert report.defective_return_count == truth["aug_high_defective_return_count"] == 16
    assert report.open_vip_order_count == truth["sibling_subsidiary_open_vip_order_count"] == 12
    assert report.affected_vip_customer_count == 12
    assert report.affected_vip_customer_ids == truth["sibling_subsidiary_open_vip_customer_ids"]
    assert set(report.owner_md_contacts.keys()) == {"kim_jihoon", "park_seoyeon"}
    assert "SUP-OEM-01" in report.owner_md_contacts["kim_jihoon"]
    assert "SUP-SUB-02" in report.owner_md_contacts["park_seoyeon"]


def test_local_graph_engine_fails_fast_on_missing_dir(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        LocalSupplyGraphEngine.from_csv_dir(tmp_path / "nonexistent_csv_dir")


def test_action_store_proposals_and_idempotency() -> None:
    store = ActionProposalStore()
    try:
        hold1, created1 = propose_settlement_hold(
            store,
            supplier_id="SUP-OEM-01",
            hold_amount_krw=15_000_000,
            reason="Defective SKU-ELEC-001 spike",
            evidence_query_id="bq-job-001",
            idempotency_key="hold-sup-oem-01-2026-08",
        )
        hold2, created2 = propose_settlement_hold(
            store,
            supplier_id="SUP-OEM-01",
            hold_amount_krw=15_000_000,
            reason="Duplicate retry",
            evidence_query_id="bq-job-001",
            idempotency_key="hold-sup-oem-01-2026-08",
        )
        assert created1 is True
        assert created2 is False
        assert hold1.proposal_id == hold2.proposal_id
        assert hold1.status == ActionStatus.PENDING_APPROVAL

        coupon, coupon_created = propose_vip_coupon(
            store,
            customer_ids=["CUST-0004", "CUST-0006", "CUST-0004"],
            coupon_amount_krw=20_000,
            reason="VIP proactive care",
            evidence_query_id="graph-run-001",
            idempotency_key="vip-coupon-2026-08",
        )
        assert coupon_created is True
        assert coupon.status == ActionStatus.PENDING_APPROVAL
        assert coupon.payload["customer_count"] == 2
        assert coupon.payload["total_budget_krw"] == 40_000
    finally:
        store.close()


def test_hitl_graph_interrupt_approve_and_idempotent_replay() -> None:
    store = ActionProposalStore()
    try:
        graph = build_hitl_action_graph(store, checkpointer=MemorySaver())
        config = {"configurable": {"thread_id": "hitl-approve-thread-1"}}
        initial_input = {
            "action_type": ActionType.SETTLEMENT_HOLD.value,
            "idempotency_key": "idem-hold-approve-001",
            "evidence_query_id": "bq-evidence-2026-08",
            "params": {
                "supplier_id": "SUP-OEM-01",
                "hold_amount_krw": 18_000_000,
                "reason": "16 defective high-severity returns on SKU-ELEC-001",
            },
        }

        paused = graph.invoke(initial_input, config=config)
        assert "__interrupt__" in paused
        proposal_id = paused["proposal_id"]

        stored_before = store.get_by_proposal_id(proposal_id)
        assert stored_before is not None
        assert stored_before.status == ActionStatus.PENDING_APPROVAL
        assert stored_before.execution_receipt is None

        resumed = graph.invoke(
            Command(resume={"approved": True, "approver": "md-lead"}),
            config=config,
        )
        assert resumed["status"] == ActionStatus.APPROVED_EXECUTED.value
        assert resumed["approver"] == "md-lead"
        assert resumed["execution_receipt"] == f"EXEC-{proposal_id}"

        stored_after = store.get_by_proposal_id(proposal_id)
        assert stored_after is not None
        assert stored_after.status == ActionStatus.APPROVED_EXECUTED
        assert stored_after.approver == "md-lead"

        replay_config = {"configurable": {"thread_id": "hitl-approve-thread-replay"}}
        replayed = graph.invoke(initial_input, config=replay_config)
        assert "__interrupt__" not in replayed
        assert replayed["deduplicated"] is True
        assert replayed["proposal_id"] == proposal_id
        assert replayed["status"] == ActionStatus.APPROVED_EXECUTED.value
        assert len(store.list_proposals()) == 1
    finally:
        store.close()


def test_hitl_graph_interrupt_reject_and_invalid_retransition() -> None:
    store = ActionProposalStore()
    try:
        graph = build_hitl_action_graph(store, checkpointer=MemorySaver())
        config = {"configurable": {"thread_id": "hitl-reject-thread-1"}}

        paused = graph.invoke(
            {
                "action_type": ActionType.VIP_COUPON.value,
                "idempotency_key": "idem-coupon-reject-001",
                "evidence_query_id": "graph-evidence-2026-08",
                "params": {
                    "customer_ids": ["CUST-0004", "CUST-0006"],
                    "coupon_amount_krw": 20_000,
                    "reason": "Proactive VIP retention coupon",
                },
            },
            config=config,
        )
        assert "__interrupt__" in paused
        proposal_id = paused["proposal_id"]

        resumed = graph.invoke(
            Command(resume={"approved": False, "approver": "cs-lead"}),
            config=config,
        )
        assert resumed["status"] == ActionStatus.REJECTED.value
        assert resumed["approver"] == "cs-lead"
        assert resumed["execution_receipt"] is None

        # Unauthorized role gets PermissionError (403) BEFORE finalized ValueError (409).
        with pytest.raises(PermissionError, match="not authorized"):
            store.transition_status(
                proposal_id,
                ActionStatus.APPROVED_EXECUTED,
                approver="md-lead",
                execution_receipt="EXEC-INVALID",
            )
        # Authorized role gets ValueError (409) on already-finalized proposal.
        with pytest.raises(ValueError, match="already finalized"):
            store.transition_status(
                proposal_id,
                ActionStatus.APPROVED_EXECUTED,
                approver="cs-lead:lee",
                execution_receipt="EXEC-INVALID",
            )
    finally:
        store.close()


def test_a2a_server_agent_card_and_message_send_endpoints() -> None:
    store = ActionProposalStore()
    executor = GuogleStoreA2AExecutor.from_local_artifacts(action_store=store)
    app = create_a2a_asgi_app(base_url="http://testserver", executor=executor)

    async def _run_http_checks() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            health = await client.get("/healthz")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}

            card_resp = await client.get("/.well-known/agent-card.json")
            assert card_resp.status_code == 200
            card = card_resp.json()
            assert card["name"] == "GuogleStore Enterprise Retail Agent"
            interfaces = card["supportedInterfaces"]
            assert any(iface["protocolVersion"] == "1.0" for iface in interfaces)
            assert {s["id"] for s in card["skills"]} == {
                "retail_analytics",
                "supply_blast_radius",
                "hitl_action_proposal",
            }

            rpc_resp = await client.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "req-blast-1",
                    "method": "SendMessage",
                    "params": {
                        "message": {
                            "messageId": "msg-1",
                            "role": "ROLE_USER",
                            "parts": [{"text": "SKU-ELEC-001 blast radius analysis"}],
                        }
                    },
                },
            )
            assert rpc_resp.status_code == 200
            rpc_body = rpc_resp.json()
            assert rpc_body["id"] == "req-blast-1"
            blast_payload = json.loads(rpc_body["result"]["parts"][0]["text"])
            assert blast_payload["skill"] == "supply_blast_radius"
            assert blast_payload["report"]["defective_return_count"] == 16
            assert blast_payload["report"]["open_vip_order_count"] == 12
            assert blast_payload["report"]["affected_vip_customer_count"] == 12

            alias_resp = await client.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "req-alias-2",
                    "method": "message/send",
                    "params": {
                        "message": {
                            "messageId": "msg-2",
                            "role": "ROLE_USER",
                            "parts": [{"text": "2026년 8월 실적 요약"}],
                        }
                    },
                },
            )
            assert alias_resp.status_code == 200
            alias_payload = json.loads(alias_resp.json()["result"]["parts"][0]["text"])
            assert alias_payload["skill"] == "retail_analytics"
            assert alias_payload["aug_2026_totals"]["gmv_krw"] == 29_386_000

            rest_resp = await client.post(
                "/message:send",
                json={
                    "message": {
                        "messageId": "msg-3",
                        "role": "ROLE_USER",
                        "parts": [
                            {
                                "text": (
                                    "SUP-OEM-01 settlement hold 15000000 "
                                    "idempotency_key=a2a-test-hold-1"
                                )
                            }
                        ],
                    }
                },
            )
            assert rest_resp.status_code == 200
            rest_payload = json.loads(rest_resp.json()["message"]["parts"][0]["text"])
            assert rest_payload["skill"] == "hitl_action_proposal"
            assert rest_payload["proposal"]["status"] == ActionStatus.PENDING_APPROVAL.value
            assert rest_payload["proposal"]["target_entity_id"] == "SUP-OEM-01"

            bad_method = await client.post(
                "/",
                json={"jsonrpc": "2.0", "id": "req-err", "method": "UnknownMethod", "params": {}},
            )
            assert bad_method.status_code == 200
            assert bad_method.json()["error"]["code"] == -32601

    try:
        asyncio.run(_run_http_checks())
    finally:
        store.close()


def test_spanner_ddl_gql_and_gemini_enterprise_template_assets() -> None:
    ddl = (PHASE3_DIR / "spanner_graph_schema.sql").read_text(encoding="utf-8")
    assert "CREATE PROPERTY GRAPH GuogleStoreSupplyGraph" in ddl
    assert "CREATE TABLE SharedComponents" in ddl
    assert "CREATE TABLE ProductComponents" in ddl
    assert "CREATE TABLE ActionProposals" in ddl
    assert "DEFAULT ('PENDING_APPROVAL')" in ddl
    assert "ck_action_approver_required" in ddl
    assert "ck_action_receipt_required" in ddl
    assert "confirmed_at" in ddl
    assert "LABEL SUBSIDIARY_OF" in ddl
    assert "LABEL USES_COMPONENT" in ddl
    assert "COMP-NONE" not in ddl

    fgac = (PHASE3_DIR / "spanner_fgac.sql").read_text(encoding="utf-8")
    fgac_norm = " ".join(fgac.split())
    assert "CREATE ROLE guoglestore_ops_proposer" in fgac_norm
    assert "CREATE ROLE guoglestore_ops_executor" in fgac_norm
    assert "GRANT SELECT, INSERT (" in fgac_norm
    proposer_insert = fgac_norm.split("GRANT SELECT, INSERT (", 1)[1].split(")", 1)[0]
    for restricted_col in ("status", "approver", "execution_receipt", "decided_at", "executed_at"):
        assert restricted_col not in proposer_insert
    assert "ON TABLE ActionProposals TO ROLE guoglestore_ops_proposer" in fgac_norm
    assert "GRANT SELECT ON PROPERTY GRAPH" not in fgac_norm
    assert "GRANT SELECT, UPDATE (" in fgac_norm

    gql = (PHASE3_DIR / "spanner_blast_radius.gql").read_text(encoding="utf-8")
    assert "GRAPH GuogleStoreSupplyGraph" in gql
    assert "SUBSIDIARY_OF" in gql
    assert "USES_COMPONENT" in gql
    assert "membership_tier: 'vip'" in gql
    assert "@start_utc" in gql and "@end_utc" in gql
    assert "sibling_sup.supplier_id <> defective_sup.supplier_id" in gql

    template = json.loads(
        (PHASE3_DIR / "gemini_enterprise_agent_card.json").read_text(encoding="utf-8")
    )
    parsed_card = ParseDict(template, AgentCard())
    assert parsed_card.name == "GuogleStore Enterprise Retail Agent"
    assert len(parsed_card.skills) == 3
    assert any(
        iface["url"].startswith("<CLOUD_RUN_URL>") and iface["protocolVersion"] == "1.0"
        for iface in template["supportedInterfaces"]
    )
    assert "google_oauth2_3lo" in template["securitySchemes"]
    assert "oauth2SecurityScheme" in template["securitySchemes"]["google_oauth2_3lo"]


def test_a2a_server_v03_compat_and_public_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from phase3_enterprise.register_gemini_enterprise import build_agent_payload

    monkeypatch.setenv("A2A_PUBLIC_URL", "https://example-cloud-run.a.run.app")
    store = ActionProposalStore()
    executor = GuogleStoreA2AExecutor.from_local_artifacts(
        action_store=store,
        live_agent_hook=lambda q: f"Live answer for: {q}",
    )
    app = create_a2a_asgi_app(executor=executor)

    async def _run_v03_checks() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            v1_card = (await client.get("/.well-known/agent-card.json")).json()
            assert v1_card["supportedInterfaces"][0]["url"] == "https://example-cloud-run.a.run.app/"

            v03_card = (await client.get("/.well-known/agent.json")).json()
            assert v03_card["protocolVersion"] == "0.3.0"
            assert v03_card["url"] == "https://example-cloud-run.a.run.app/"

            rpc_resp = await client.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "v03-1",
                    "method": "message/send",
                    "params": {
                        "message": {
                            "kind": "message",
                            "messageId": "m-v03-1",
                            "role": "user",
                            "parts": [{"kind": "text", "text": "2026년 8월 GMV 알려줘"}],
                        }
                    },
                },
            )
            assert rpc_resp.status_code == 200
            body = rpc_resp.json()
            assert body["result"]["kind"] == "message"
            assert body["result"]["role"] == "agent"
            assert body["result"]["parts"][0]["kind"] == "text"
            assert body["result"]["parts"][0]["text"] == "Live answer for: 2026년 8월 GMV 알려줘"

    try:
        asyncio.run(_run_v03_checks())
    finally:
        store.close()

    payload = build_agent_payload(cloud_run_url="https://example-cloud-run.a.run.app")
    assert payload["state"] == "ENABLED"
    assert payload["published"] is True
    assert payload["shared"] is True
    parsed_card = json.loads(payload["a2aAgentDefinition"]["jsonAgentCard"])
    assert parsed_card["protocolVersion"] == "0.3.0"
    assert parsed_card["url"] == "https://example-cloud-run.a.run.app/"


def test_action_policy_caps_rbac_and_audit_fields() -> None:
    store = ActionProposalStore()
    try:
        with pytest.raises(ValueError, match="exceeds OKF policy cap"):
            propose_vip_coupon(
                store,
                customer_ids=["CUST-0004"],
                coupon_amount_krw=VIP_COUPON_MAX_KRW + 1,
                reason="Over-cap coupon",
                evidence_query_id="graph-run-cap-1",
                idempotency_key="vip-cap-breach-1",
            )

        with pytest.raises(ValueError, match="exceeds OKF policy cap"):
            propose_settlement_hold(
                store,
                supplier_id="SUP-OEM-01",
                hold_amount_krw=SETTLEMENT_HOLD_MAX_KRW + 1,
                reason="Over-cap settlement hold",
                evidence_query_id="bq-job-cap-1",
                idempotency_key="hold-cap-breach-1",
            )

        assert APPROVER_ROLES_BY_ACTION[ActionType.SETTLEMENT_HOLD] == frozenset(
            {"md-lead", "finance-controller"}
        )
        assert APPROVER_ROLES_BY_ACTION[ActionType.VIP_COUPON] == frozenset({"cs-lead"})

        graph = build_hitl_action_graph(store, checkpointer=MemorySaver())
        config = {"configurable": {"thread_id": "rbac-hold-thread-1"}}
        paused = graph.invoke(
            {
                "action_type": ActionType.SETTLEMENT_HOLD.value,
                "idempotency_key": "idem-rbac-hold-001",
                "evidence_query_id": "bq-evidence-rbac-01",
                "policy_ref": "policies/supply-recall-settlement-hold.md",
                "trace_id": "trace-ops-2026-08-001",
                "params": {
                    "supplier_id": "SUP-OEM-01",
                    "hold_amount_krw": 20_000_000,
                    "reason": "COMP-BATT-L9 blast radius hold",
                },
            },
            config=config,
        )
        assert "__interrupt__" in paused
        proposal_id = paused["proposal_id"]

        stored = store.get_by_proposal_id(proposal_id)
        assert stored is not None
        assert stored.policy_ref == "policies/supply-recall-settlement-hold.md"
        assert stored.trace_id == "trace-ops-2026-08-001"
        assert stored.status == ActionStatus.PENDING_APPROVAL

        with pytest.raises(PermissionError, match="not authorized"):
            graph.invoke(
                Command(resume={"approved": True, "approver": "cs-lead"}),
                config=config,
            )

        still_pending = store.get_by_proposal_id(proposal_id)
        assert still_pending is not None
        assert still_pending.status == ActionStatus.PENDING_APPROVAL
        assert still_pending.execution_receipt is None

        vip_config = {"configurable": {"thread_id": "rbac-vip-thread-1"}}
        vip_paused = graph.invoke(
            {
                "action_type": ActionType.VIP_COUPON.value,
                "idempotency_key": "idem-rbac-vip-001",
                "evidence_query_id": "graph-evidence-rbac-01",
                "policy_ref": "policies/vip-compensation-coupon.md",
                "trace_id": "trace-ops-2026-08-002",
                "params": {
                    "customer_ids": ["CUST-0004", "CUST-0006"],
                    "coupon_amount_krw": 50_000,
                    "reason": "COMP-BATT-L9 VIP proactive coupon",
                },
            },
            config=vip_config,
        )
        vip_resumed = graph.invoke(
            Command(resume={"approved": True, "approver": "cs-lead:kim_cs"}),
            config=vip_config,
        )
        assert vip_resumed["status"] == ActionStatus.APPROVED_EXECUTED.value
        vip_stored = store.get_by_proposal_id(vip_paused["proposal_id"])
        assert vip_stored is not None
        assert vip_stored.policy_ref == "policies/vip-compensation-coupon.md"
        assert vip_stored.trace_id == "trace-ops-2026-08-002"
    finally:
        store.close()


def test_separate_lob_agent_cards_schema_scopes_and_non_goals() -> None:
    finance_raw = json.loads((PHASE3_DIR / "finance_agent_card.json").read_text(encoding="utf-8"))
    finance_card = ParseDict(finance_raw, AgentCard())
    assert [s.id for s in finance_card.skills] == ["retail_analytics"]
    assert "Non-goal:" in finance_card.description
    assert "supply-chain" in finance_card.description
    assert any(
        iface["url"].startswith("<CLOUD_RUN_FINANCE_URL>") and iface["protocolVersion"] == "1.0"
        for iface in finance_raw["supportedInterfaces"]
    )
    finance_scopes = finance_raw["securitySchemes"]["google_oauth2_3lo"]["oauth2SecurityScheme"][
        "flows"
    ]["authorizationCode"]["scopes"]
    assert "https://www.googleapis.com/auth/bigquery.readonly" in finance_scopes
    assert "https://www.googleapis.com/auth/spanner.data" not in finance_scopes

    ops_raw = json.loads((PHASE3_DIR / "ops_agent_card.json").read_text(encoding="utf-8"))
    ops_card = ParseDict(ops_raw, AgentCard())
    assert {s.id for s in ops_card.skills} == {"supply_blast_radius", "hitl_action_proposal"}
    assert "Non-goal:" in ops_card.description
    assert "HITL approval" in ops_card.description
    assert any(
        iface["url"].startswith("<CLOUD_RUN_OPS_URL>") and iface["protocolVersion"] == "1.0"
        for iface in ops_raw["supportedInterfaces"]
    )
    ops_scopes = ops_raw["securitySchemes"]["google_oauth2_3lo"]["oauth2SecurityScheme"]["flows"][
        "authorizationCode"
    ]["scopes"]
    assert "https://www.googleapis.com/auth/spanner.data" in ops_scopes
    assert "https://www.googleapis.com/auth/bigquery.readonly" not in ops_scopes


def test_lob_profile_finance_and_ops_cards_and_routing_isolation() -> None:
    from phase3_enterprise.ops_agent import OpsAgentResponse
    from phase3_enterprise.register_gemini_enterprise import build_agent_payload

    finance_store = ActionProposalStore()
    ops_store = ActionProposalStore()
    finance_executor = GuogleStoreA2AExecutor.from_local_artifacts(
        action_store=finance_store,
        lob_profile="finance",
        live_agent_hook=lambda q: f"Finance hook: {q}",
    )
    ops_executor = GuogleStoreA2AExecutor.from_local_artifacts(
        action_store=ops_store,
        lob_profile="ops",
        live_ops_hook=lambda q: OpsAgentResponse(
            status="draft_proposed",
            answer_md=f"Ops hook answer for: {q}",
            cited_policies=["policies/supply-recall-settlement-hold.md"],
            proposal_id="PROP-TEST-001",
            proposal_status="PENDING_APPROVAL",
            evidence_query_id="GRAPH-BR-SKU-ELEC-001-2026-08-001",
            required_approver_roles=["md-lead", "finance-controller"],
        ),
    )
    ops_local_executor = GuogleStoreA2AExecutor.from_local_artifacts(
        action_store=ops_store,
        lob_profile="ops",
    )

    finance_app = create_a2a_asgi_app(
        base_url="https://finance-test.a.run.app",
        executor=finance_executor,
    )
    ops_app = create_a2a_asgi_app(
        base_url="https://ops-test.a.run.app",
        executor=ops_executor,
    )
    ops_local_app = create_a2a_asgi_app(
        base_url="https://ops-local.a.run.app",
        executor=ops_local_executor,
    )

    async def _run_lob_checks() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=finance_app),
            base_url="https://finance-test.a.run.app",
        ) as fin_client:
            fin_card = (await fin_client.get("/.well-known/agent-card.json")).json()
            assert fin_card["name"] == "GuogleStore Finance Agent"
            assert "Non-goal:" in fin_card["description"]
            assert [s["id"] for s in fin_card["skills"]] == ["retail_analytics"]

            # Even with Blast Radius / settlement keywords, finance profile never invokes ops branches.
            fin_resp = await fin_client.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "fin-iso-1",
                    "method": "message/send",
                    "params": {
                        "message": {
                            "messageId": "m-fin-1",
                            "role": "ROLE_USER",
                            "parts": [{"text": "SUP-OEM-01 settlement hold 15000000 blast radius"}],
                        }
                    },
                },
            )
            fin_payload = json.loads(fin_resp.json()["result"]["parts"][0]["text"])
            assert fin_payload["skill"] == "retail_analytics"
            assert fin_payload["mode"] == "live_agent_hook"
            assert "Finance hook:" in fin_payload["answer"]
            assert len(finance_store.list_proposals()) == 0

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ops_app),
            base_url="https://ops-test.a.run.app",
        ) as ops_client:
            ops_card = (await ops_client.get("/.well-known/agent-card.json")).json()
            assert ops_card["name"] == "GuogleStore Ops Agent"
            assert "Non-goal:" in ops_card["description"]
            assert [s["id"] for s in ops_card["skills"]] == [
                "supply_blast_radius",
                "hitl_action_proposal",
            ]

            # v0.3 message/send unwraps clean markdown answer for Gemini Enterprise.
            ops_v03 = await ops_client.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "ops-live-1",
                    "method": "message/send",
                    "params": {
                        "message": {
                            "kind": "message",
                            "messageId": "m-ops-1",
                            "role": "user",
                            "parts": [{"kind": "text", "text": "SUP-OEM-01 정산 보류 15000000원"}],
                        }
                    },
                },
            )
            assert ops_v03.status_code == 200
            assert ops_v03.json()["result"]["parts"][0]["text"] == (
                "Ops hook answer for: SUP-OEM-01 정산 보류 15000000원"
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ops_local_app),
            base_url="https://ops-local.a.run.app",
        ) as ops_local_client:
            # Finance query sent to Ops local fallback must refuse out-of-scope, never return GMV totals.
            oos_resp = await ops_local_client.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "ops-oos-1",
                    "method": "message/send",
                    "params": {
                        "message": {
                            "messageId": "m-ops-oos",
                            "role": "ROLE_USER",
                            "parts": [{"text": "2026년 8월 GMV와 순매출 알려줘"}],
                        }
                    },
                },
            )
            oos_payload = json.loads(oos_resp.json()["result"]["parts"][0]["text"])
            assert oos_payload["status"] == "refused_out_of_scope"
            assert oos_payload["redirect_agent"] == "finance_agent"
            assert "aug_2026_totals" not in oos_payload

    try:
        asyncio.run(_run_lob_checks())
    finally:
        finance_store.close()
        ops_store.close()

    fin_reg = build_agent_payload(
        cloud_run_url="https://finance-test.a.run.app",
        lob_profile="finance",
    )
    assert fin_reg["displayName"] == "GuogleStore Finance Agent"
    fin_reg_card = json.loads(fin_reg["a2aAgentDefinition"]["jsonAgentCard"])
    assert [s["id"] for s in fin_reg_card["skills"]] == ["retail_analytics"]
    assert "Non-goal:" in fin_reg_card["description"]

    ops_reg = build_agent_payload(
        cloud_run_url="https://ops-test.a.run.app",
        lob_profile="ops",
    )
    assert ops_reg["displayName"] == "GuogleStore Ops Agent"
    ops_reg_card = json.loads(ops_reg["a2aAgentDefinition"]["jsonAgentCard"])
    assert [s["id"] for s in ops_reg_card["skills"]] == [
        "supply_blast_radius",
        "hitl_action_proposal",
    ]
    assert "Non-goal:" in ops_reg_card["description"]


def test_action_store_multithreaded_lock_concurrency() -> None:
    from concurrent.futures import ThreadPoolExecutor

    store = ActionProposalStore(":memory:")
    assert hasattr(store, "_lock")
    try:
        def _worker(idx: int) -> tuple[str, bool]:
            draft, created = propose_settlement_hold(
                store,
                supplier_id="SUP-OEM-01",
                hold_amount_krw=10_000_000,
                reason=f"Concurrent thread {idx}",
                evidence_query_id="graph-thread-test",
                idempotency_key=f"idem-thread-{idx % 4}",
            )
            return draft.proposal_id, created

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_worker, range(16)))

        created_count = sum(1 for _, created in results if created)
        assert created_count == 4
        assert len({pid for pid, _ in results}) == 4
        assert len(store.list_proposals()) == 4
    finally:
        store.close()


def test_deploy_spanner_graph_row_builder() -> None:
    from phase3_enterprise.deploy_spanner_graph import build_spanner_table_rows

    payloads = build_spanner_table_rows(DEFAULT_CSV_DIR)
    counts = {table: len(rows) for table, (_, rows) in payloads.items()}
    assert counts["Suppliers"] == 12
    assert counts["SupplierHierarchy"] == 9
    assert counts["SharedComponents"] == 4
    assert counts["Products"] == 12
    assert counts["ProductComponents"] >= 4
    assert counts["Customers"] == 188
    assert counts["Orders"] == 901
    assert counts["OrderItems"] == 1385
    assert counts["ReturnsClaims"] == 109
    comp_ids = {row[0] for row in payloads["SharedComponents"][1]}
    assert "COMP-NONE" not in comp_ids


def test_local_graph_detects_same_subsidiary_sibling_oem_shared_component(tmp_path: Path) -> None:
    import csv

    for csv_file in DEFAULT_CSV_DIR.glob("*.csv"):
        (tmp_path / csv_file.name).write_text(csv_file.read_text(encoding="utf-8"), encoding="utf-8")

    def _append_dict_row(filename: str, row_data: dict[str, str]) -> None:
        path = tmp_path / filename
        with path.open("r", encoding="utf-8", newline="") as rf:
            fieldnames = csv.DictReader(rf).fieldnames or []
        with path.open("a", encoding="utf-8", newline="") as wf:
            writer = csv.DictWriter(wf, fieldnames=fieldnames)
            writer.writerow(row_data)

    _append_dict_row(
        "raw_products.csv",
        {
            "sku_id": "SKU-SAME-SUB-99",
            "supplier_id": "SUP-OEM-02",
            "product_name": "같은 자회사 형제 OEM 제품",
            "category_l1": "electronics",
            "category_l2": "audio",
            "list_price_krw": "500000",
            "cost_krw": "300000",
            "shared_component_id": "COMP-BATT-L9",
        },
    )
    _append_dict_row(
        "raw_orders.csv",
        {
            "order_event_id": "EVT-SAME-SUB-01",
            "order_id": "ORD-SAME-SUB-01",
            "customer_id": "CUST-0004",
            "channel_id": "own_app",
            "payment_method": "card",
            "order_status": "paid",
            "gross_order_amount_krw": "500000",
            "company_coupon_krw": "0",
            "platform_coupon_krw": "0",
            "customer_paid_krw": "500000",
            "ordered_at": "2026-08-20T01:00:00Z",
            "updated_at": "2026-08-20T01:00:00Z",
        },
    )
    _append_dict_row(
        "raw_order_items.csv",
        {
            "order_item_id": "ITEM-SAME-SUB-01",
            "order_id": "ORD-SAME-SUB-01",
            "sku_id": "SKU-SAME-SUB-99",
            "quantity": "1",
            "unit_price_krw": "500000",
            "item_gross_krw": "500000",
            "item_company_coupon_krw": "0",
            "item_platform_coupon_krw": "0",
            "item_status": "paid",
            "confirmed_at": "",
        },
    )

    engine = LocalSupplyGraphEngine.from_csv_dir(tmp_path)
    report = engine.run_blast_radius()
    assert "SUP-OEM-02" in report.sibling_supplier_ids
    assert "SKU-SAME-SUB-99" in report.affected_sibling_sku_ids
    assert "ORD-SAME-SUB-01" in report.open_vip_order_ids


def test_spanner_live_adapters_and_ops_model_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from datetime import datetime, timedelta, timezone
    import inspect

    from phase3_enterprise.ops_agent import (
        DEFAULT_OPS_MODEL_ID,
        OpsToolKit,
        resolve_ops_model_id,
        run_ops_agent,
    )
    from phase3_enterprise.spanner_live import SpannerActionProposalStore, SpannerGraphEngine

    assert "trace_id" in inspect.signature(run_ops_agent).parameters

    monkeypatch.delenv("OPS_GEMINI_MODEL_ID", raising=False)
    monkeypatch.delenv("GEMINI_MODEL_ID", raising=False)
    assert DEFAULT_OPS_MODEL_ID == "gemini-4-neon"
    assert resolve_ops_model_id() == "gemini-4-neon"
    monkeypatch.setenv("GEMINI_MODEL_ID", "gemini-2.5-pro")
    assert resolve_ops_model_id() == "gemini-2.5-pro"
    monkeypatch.setenv("OPS_GEMINI_MODEL_ID", "gemini-4-carbon")
    assert resolve_ops_model_id() == "gemini-4-carbon"
    assert resolve_ops_model_id("custom-model") == "custom-model"

    class _FakeSpannerTxn:
        def __init__(self, rows_by_id: dict[str, list[Any]]) -> None:
            self._rows = rows_by_id

        def execute_sql(
            self,
            sql: str,
            params: dict[str, Any] | None = None,
            param_types: dict[str, Any] | None = None,
        ) -> list[list[Any]]:
            del param_types
            params = params or {}
            if "GRAPH GuogleStoreSupplyGraph" in sql:
                return [
                    [
                        "SKU-ELEC-001",
                        "RET-00001",
                        "SUP-OEM-01",
                        "SUP-HOLD-01",
                        "COMP-BATT-L9",
                        "SUP-SUB-02",
                        "SKU-LIV-001",
                        "ORD-2026-00001",
                        "CUST-0004",
                    ]
                ]
            if "FROM Suppliers" in sql:
                return [
                    ["SUP-HOLD-01", None, "kim_jihoon"],
                    ["SUP-SUB-01", "SUP-HOLD-01", "kim_jihoon"],
                    ["SUP-OEM-01", "SUP-SUB-01", "kim_jihoon"],
                    ["SUP-SUB-02", "SUP-HOLD-01", "park_seoyeon"],
                ]
            if "WHERE idempotency_key = @idempotency_key" in sql:
                key = params["idempotency_key"]
                return [r for r in self._rows.values() if r[1] == key]
            if "WHERE proposal_id = @proposal_id" in sql:
                row = self._rows.get(params["proposal_id"])
                if row is None:
                    return []
                if "CURRENT_TIMESTAMP() AS spanner_now" in sql:
                    return [[*row, datetime.now(timezone.utc)]]
                return [row]
            if "WHERE status = @status" in sql:
                status = params["status"]
                return [r for r in self._rows.values() if r[8] == status]
            return list(self._rows.values())

        def execute_update(
            self,
            sql: str,
            params: dict[str, Any] | None = None,
            param_types: dict[str, Any] | None = None,
        ) -> int:
            del param_types
            params = params or {}
            if sql.strip().startswith("INSERT INTO ActionProposals"):
                # FGAC column-level INSERT omits status/approver/execution_receipt so DB DEFAULT applies.
                assert "status" not in params
                pid = params["proposal_id"]
                self._rows[pid] = [
                    pid,
                    params["idempotency_key"],
                    params["action_type"],
                    params["target_entity_id"],
                    params["payload_json"],
                    params["evidence_query_id"],
                    params["policy_ref"],
                    params["trace_id"],
                    "PENDING_APPROVAL",
                    params["proposed_by"],
                    None,
                    None,
                    params["created_at"],
                    None,
                    None,
                    None,
                    None,
                ]
                return 1
            if sql.strip().startswith("UPDATE ActionProposals"):
                pid = params["proposal_id"]
                row = self._rows.get(pid)
                if "SET execution_lease_until = NULL" in sql and "status = @status" not in sql:
                    if row is None or row[8] != "APPROVED_EXECUTING":
                        return 0
                    if "attempt_token" in params and row[16] != params["attempt_token"]:
                        return 0
                    row[15] = None
                    return 1
                expected_status = (
                    "APPROVED_EXECUTING"
                    if "status = 'APPROVED_EXECUTING'" in sql
                    else "PENDING_APPROVAL"
                )
                if row is None or row[8] != expected_status:
                    return 0
                row[8] = params["status"]
                row[10] = params["approver"]
                if "execution_receipt = NULL" in sql:
                    row[11] = None
                elif "execution_receipt" in params:
                    row[11] = params["execution_receipt"]
                if "decided_at = CURRENT_TIMESTAMP()" in sql and row[13] is None:
                    row[13] = datetime.now(timezone.utc)
                elif "decided_at = COALESCE(decided_at, CURRENT_TIMESTAMP())" in sql and row[13] is None:
                    row[13] = datetime.now(timezone.utc)
                elif "decided_at" in params and row[13] is None:
                    row[13] = params["decided_at"]
                if "executed_at = NULL" in sql:
                    row[14] = None
                elif "executed_at = CURRENT_TIMESTAMP()" in sql:
                    row[14] = datetime.now(timezone.utc)
                elif "executed_at" in params:
                    row[14] = params["executed_at"]
                if "execution_lease_until = NULL" in sql:
                    row[15] = None
                elif "TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL @lease_seconds SECOND)" in sql:
                    row[15] = datetime.now(timezone.utc) + timedelta(
                        seconds=int(params["lease_seconds"])
                    )
                elif "execution_lease_until" in params:
                    row[15] = params["execution_lease_until"]
                if "attempt_token" in params and "SET" in sql and "attempt_token = @attempt_token" in sql.split("WHERE")[0]:
                    row[16] = params["attempt_token"]
                return 1
            if sql.strip().startswith("DELETE FROM ActionProposals"):
                pid = params["proposal_id"]
                return 1 if self._rows.pop(pid, None) is not None else 0
            raise AssertionError(f"Unexpected DML: {sql}")

    class _FakeSpannerDatabase:
        def __init__(self) -> None:
            self.rows_by_id: dict[str, list[Any]] = {}

        @contextmanager
        def snapshot(self, multi_use: bool = False) -> Any:
            del multi_use
            yield _FakeSpannerTxn(self.rows_by_id)

        def run_in_transaction(self, func: Any) -> Any:
            return func(_FakeSpannerTxn(self.rows_by_id))

    fake_db = _FakeSpannerDatabase()
    graph_engine = SpannerGraphEngine(database=fake_db)
    store = SpannerActionProposalStore(database=fake_db)

    report = graph_engine.analyze_blast_radius()
    assert report.defective_sku_ids == ["SKU-ELEC-001"]
    assert report.shared_component_ids == ["COMP-BATT-L9"]
    assert report.upward_paths == [["SUP-OEM-01", "SUP-SUB-01", "SUP-HOLD-01"]]
    assert report.owner_md_contacts == {
        "kim_jihoon": ["SUP-HOLD-01", "SUP-OEM-01", "SUP-SUB-01"],
        "park_seoyeon": ["SUP-SUB-02"],
    }

    toolkit = OpsToolKit(
        graph_engine=graph_engine,
        store=store,
        query_id="spanner-unit-1",
        trace_id="trace-test-123",
    )
    br_out = json.loads(
        toolkit.query_supply_blast_radius(sku_id="SKU-ELEC-001", kst_month="2026-08")
    )
    assert br_out["report"]["defective_return_count"] == 1
    toolkit.read_ops_okf_policy("policies/supply-recall-settlement-hold.md")

    hold_out = json.loads(
        toolkit.propose_settlement_hold_tool(
            supplier_id="SUP-OEM-01",
            hold_amount_krw=15_000_000,
            reason="Spanner unit test",
            evidence_query_id=br_out["evidence_query_id"],
            policy_ref="policies/supply-recall-settlement-hold.md",
            idempotency_key="spanner-unit-idem-1",
        )
    )
    assert hold_out["ok"] is True
    assert hold_out["created"] is True
    pid = hold_out["proposal_id"]
    stored_hold = store.get_by_proposal_id(pid)
    assert stored_hold is not None
    assert stored_hold.trace_id == "trace-test-123"

    dedup_out = json.loads(
        toolkit.propose_settlement_hold_tool(
            supplier_id="SUP-OEM-01",
            hold_amount_krw=15_000_000,
            reason="Spanner unit dup",
            evidence_query_id=br_out["evidence_query_id"],
            policy_ref="policies/supply-recall-settlement-hold.md",
            idempotency_key="spanner-unit-idem-1",
        )
    )
    assert dedup_out["created"] is False
    assert dedup_out["proposal_id"] == pid

    with pytest.raises(PermissionError, match="not authorized"):
        store.finalize_decision(
            pid,
            ActionStatus.APPROVED_EXECUTED,
            approver="cs-lead",
            execution_receipt=f"EXEC-{pid}",
        )

    with pytest.raises(ValueError, match="execution_receipt"):
        store.finalize_decision(pid, ActionStatus.APPROVED_EXECUTED, approver="md-lead")

    finalized = store.finalize_decision(
        pid,
        ActionStatus.APPROVED_EXECUTED,
        approver="md-lead",
        execution_receipt=f"EXEC-{pid}",
    )
    assert finalized.status == ActionStatus.APPROVED_EXECUTED
    assert finalized.execution_receipt == f"EXEC-{pid}"

    # Verify SpannerActionProposalStore claim_for_execution -> cancel_execution (APPROVED_EXECUTING -> REJECTED)
    cancel_draft, _ = propose_settlement_hold(
        store,
        supplier_id="SUP-OEM-01",
        hold_amount_krw=10_000_000,
        reason="Spanner cancel test",
        evidence_query_id="ev-spanner-cancel",
        idempotency_key="spanner-unit-cancel-1",
    )
    claimed_sp = store.claim_for_execution(cancel_draft.proposal_id, approver="md-lead:kim")
    # Active lease must block manual complete_execution (expected_attempt_token=None) to prevent split-brain!
    with pytest.raises(ValueError, match="active execution lease"):
        store.complete_execution(
            cancel_draft.proposal_id,
            approver="finance-controller:park",
            execution_receipt="ERP-MANUAL-RACE",
            expected_attempt_token=None,
        )
    store.release_execution_lease(cancel_draft.proposal_id, attempt_token=claimed_sp.attempt_token)
    canceled = store.cancel_execution(cancel_draft.proposal_id, approver="finance-controller:park")
    assert canceled.status == ActionStatus.REJECTED
    assert canceled.approver == "md-lead:kim"
    assert canceled.execution_receipt is None
    assert store.delete_proposal(cancel_draft.proposal_id) is True

    assert len(store.list_all()) == 1
    assert store.delete_proposal(pid) is True
    assert store.list_all() == []

    local_store = ActionProposalStore(":memory:")
    try:
        local_toolkit = OpsToolKit(
            graph_engine=graph_engine,
            store=local_store,
            query_id="local-trace-1",
            trace_id="trace-test-123",
        )
        local_br = json.loads(
            local_toolkit.query_supply_blast_radius(sku_id="SKU-ELEC-001", kst_month="2026-08")
        )
        local_toolkit.read_ops_okf_policy("policies/supply-recall-settlement-hold.md")
        local_toolkit.read_ops_okf_policy("policies/vip-compensation-coupon.md")
        local_hold = json.loads(
            local_toolkit.propose_settlement_hold_tool(
                supplier_id="SUP-OEM-01",
                hold_amount_krw=15_000_000,
                reason="Local trace_id check",
                evidence_query_id=local_br["evidence_query_id"],
                policy_ref="policies/supply-recall-settlement-hold.md",
                idempotency_key="local-trace-hold-1",
            )
        )
        local_coupon = json.loads(
            local_toolkit.propose_vip_coupon_tool(
                customer_ids=["CUST-0004"],
                coupon_amount_krw=20_000,
                reason="Local trace_id coupon check",
                evidence_query_id=local_br["evidence_query_id"],
                policy_ref="policies/vip-compensation-coupon.md",
                idempotency_key="local-trace-coupon-1",
            )
        )
        hold_record = local_store.get_by_proposal_id(local_hold["proposal_id"])
        coupon_record = local_store.get_by_proposal_id(local_coupon["proposal_id"])
        assert hold_record is not None and hold_record.trace_id == "trace-test-123"
        assert coupon_record is not None and coupon_record.trace_id == "trace-test-123"
    finally:
        local_store.close()


def test_spanner_loader_topological_sort_multi_component_and_hop_guard(tmp_path: Path) -> None:
    from phase3_enterprise.deploy_spanner_graph import (
        _topological_sort_suppliers,
        build_spanner_table_rows,
    )
    from phase3_enterprise.spanner_live import SpannerGraphEngine

    # Out-of-order 3-level hierarchy must be sorted root -> subsidiary -> oem
    unordered = [
        {"supplier_id": "SUP-OEM-99", "parent_supplier_id": "SUP-SUB-99"},
        {"supplier_id": "SUP-SUB-99", "parent_supplier_id": "SUP-HOLD-99"},
        {"supplier_id": "SUP-HOLD-99", "parent_supplier_id": ""},
    ]
    ordered_ids = [r["supplier_id"] for r in _topological_sort_suppliers(unordered)]
    assert ordered_ids == ["SUP-HOLD-99", "SUP-SUB-99", "SUP-OEM-99"]

    # Multi-component CSV split matches LocalSupplyGraphEngine M:N semantics
    for name in (
        "raw_suppliers.csv",
        "raw_customers.csv",
        "raw_orders.csv",
        "raw_order_items.csv",
        "raw_returns_claims.csv",
    ):
        (tmp_path / name).write_text((DEFAULT_CSV_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")
    prod_text = (DEFAULT_CSV_DIR / "raw_products.csv").read_text(encoding="utf-8")
    (tmp_path / "raw_products.csv").write_text(
        prod_text.replace("COMP-BATT-L9", '"COMP-BATT-L9,COMP-EXTRA-1"', 1),
        encoding="utf-8",
    )
    payloads = build_spanner_table_rows(tmp_path)
    pc_rows = payloads["ProductComponents"][1]
    assert ["SKU-ELEC-001", "COMP-BATT-L9", "primary_bom"] in pc_rows
    assert ["SKU-ELEC-001", "COMP-EXTRA-1", "primary_bom"] in pc_rows

    with pytest.raises(ValueError, match=">= 1"):
        LocalSupplyGraphEngine.from_csv_dir(DEFAULT_CSV_DIR).run_blast_radius(max_down_hops=0)
    with pytest.raises(ValueError, match=">= 1"):
        SpannerGraphEngine(database=object()).run_blast_radius(max_down_hops=0)


def test_local_graph_isomorphism_pruning_root_check_and_control_cohort_filters(tmp_path: Path) -> None:
    """Verify strict GQL isomorphism: 0-VIP pruning, root holding NULL check, and VIP/QA filters."""
    import csv

    for csv_file in DEFAULT_CSV_DIR.glob("*.csv"):
        (tmp_path / csv_file.name).write_text(csv_file.read_text(encoding="utf-8"), encoding="utf-8")

    def _append_dict_row(filename: str, row_data: dict[str, str]) -> None:
        path = tmp_path / filename
        with path.open("r", encoding="utf-8", newline="") as rf:
            fieldnames = csv.DictReader(rf).fieldnames or []
        with path.open("a", encoding="utf-8", newline="") as wf:
            writer = csv.DictWriter(wf, fieldnames=fieldnames)
            writer.writerow(row_data)

    # 1. Sibling SKU sharing COMP-BATT-L9 but with ZERO open paid VIP orders must be pruned (like GQL inner join).
    _append_dict_row(
        "raw_products.csv",
        {
            "sku_id": "SKU-ZERO-VIP-99",
            "supplier_id": "SUP-OEM-02",
            "product_name": "무주문 형제 제품",
            "category_l1": "living",
            "category_l2": "air",
            "list_price_krw": "200000",
            "cost_krw": "120000",
            "shared_component_id": "COMP-BATT-L9",
        },
    )
    # 2. Inject August paid orders on SKU-LIV-001 from a gold customer and an internal QA customer -> both must be filtered out.
    _append_dict_row(
        "raw_customers.csv",
        {
            "customer_id": "CUST-GOLD-CTRL",
            "membership_tier": "gold",
            "region": "Seoul",
            "is_internal_test": "False",
            "joined_at": "2026-01-01T00:00:00Z",
        },
    )
    _append_dict_row(
        "raw_customers.csv",
        {
            "customer_id": "CUST-QA-CTRL",
            "membership_tier": "vip",
            "region": "Seoul",
            "is_internal_test": "True",
            "joined_at": "2026-01-01T00:00:00Z",
        },
    )
    for tag, cid in (("GOLD", "CUST-GOLD-CTRL"), ("QA", "CUST-QA-CTRL")):
        _append_dict_row(
            "raw_orders.csv",
            {
                "order_event_id": f"EVT-CTRL-{tag}",
                "order_id": f"ORD-CTRL-{tag}",
                "customer_id": cid,
                "channel_id": "own_app",
                "payment_method": "card",
                "order_status": "paid",
                "gross_order_amount_krw": "249000",
                "company_coupon_krw": "0",
                "platform_coupon_krw": "0",
                "customer_paid_krw": "249000",
                "ordered_at": "2026-08-22T02:00:00Z",
                "updated_at": "2026-08-22T02:00:00Z",
            },
        )
        _append_dict_row(
            "raw_order_items.csv",
            {
                "order_item_id": f"ITEM-CTRL-{tag}",
                "order_id": f"ORD-CTRL-{tag}",
                "sku_id": "SKU-LIV-001",
                "quantity": "1",
                "unit_price_krw": "249000",
                "item_gross_krw": "249000",
                "item_company_coupon_krw": "0",
                "item_platform_coupon_krw": "0",
                "item_status": "paid",
                "confirmed_at": "",
            },
        )

    engine = LocalSupplyGraphEngine.from_csv_dir(tmp_path)
    report = engine.run_blast_radius()
    assert "SKU-ZERO-VIP-99" not in report.affected_sibling_sku_ids
    assert "ORD-CTRL-GOLD" not in report.open_vip_order_ids
    assert "ORD-CTRL-QA" not in report.open_vip_order_ids
    assert report.open_vip_order_count == 12

    # 3. max_up_hops=1 stops at SUP-SUB-01 (parent_supplier_id='SUP-HOLD-01' != ''), NOT a root holding -> 0 matches!
    shallow_report = engine.run_blast_radius(max_up_hops=1)
    assert shallow_report.root_holding_supplier_ids == []
    assert shallow_report.affected_sibling_sku_ids == []
    assert shallow_report.open_vip_order_count == 0
