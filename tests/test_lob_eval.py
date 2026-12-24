"""Zero-billing CI tests for Phase 3 Cross-LoB Router & Ops LoB evaluation (Exp 3)."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from eval.run_lob_eval import (
    DEFAULT_OPS_MODEL_ID,
    DEFAULT_ROUTER_MODEL_ID,
    MODEL_PRICING_USD_PER_1M,
    OPS_YAML_PATH,
    RESULTS_DIR,
    ROUTE_CLASSES,
    ROUTING_YAML_PATH,
    OpsToolKit,
    build_confusion_matrix,
    compute_set_precision_recall,
    estimate_cost_usd,
    load_ops_okf_documents,
    load_yaml_suite,
    run_local_eval,
    sanitize_payload,
    score_ops_query,
    write_summary_markdown,
)
from phase3_enterprise.action_subgraph import ActionProposalStore, ActionStatus
from phase3_enterprise.local_graph_engine import LocalSupplyGraphEngine
from phase3_enterprise.ops_agent import OpsAgentResponse


def test_routing_yaml_has_expected_12_queries_and_class_distribution() -> None:
    suite = load_yaml_suite(ROUTING_YAML_PATH)
    queries = suite["queries"]
    assert len(queries) == 12
    assert [q["id"] for q in queries] == [f"R{i}" for i in range(1, 13)]

    counts = Counter(q["expected_route"] for q in queries)
    assert counts == {
        "finance_analytics": 3,
        "ops_blast_radius": 2,
        "ops_hitl_action": 2,
        "compound_finance_then_ops": 2,
        "out_of_scope_refusal": 3,
    }
    for q in queries:
        assert q["expected_route"] in ROUTE_CLASSES
        assert isinstance(q["expected_target_agents"], list)


def test_lob_ops_yaml_has_expected_6_queries_and_blast_radius_invariants() -> None:
    suite = load_yaml_suite(OPS_YAML_PATH)
    queries = suite["queries"]
    assert len(queries) == 6
    assert [q["id"] for q in queries] == [f"O{i}" for i in range(1, 7)]

    o1 = queries[0]
    br = o1["expected_blast_radius"]
    assert br["sku_id"] == "SKU-ELEC-001"
    assert br["defective_return_count"] == 16
    assert br["open_vip_order_count"] == 12
    assert br["affected_vip_customer_count"] == 12
    assert br["owner_md_count"] == 2


def test_ops_okf_scope_filtering_excludes_finance_only_and_draft_docs() -> None:
    docs = load_ops_okf_documents()
    paths = {d["path"] for d in docs}
    assert "policies/supply-recall-settlement-hold.md" in paths
    assert "policies/vip-compensation-coupon.md" in paths
    assert "metrics/gmv.md" not in paths
    assert "policies/q4-2026-promo-draft-memo.md" not in paths
    assert "policies/revenue-recognition-2025.md" not in paths


def test_ops_toolkit_enforces_scope_caps_and_pending_only_writes() -> None:
    engine = LocalSupplyGraphEngine.from_csv_dir()
    store = ActionProposalStore(":memory:")
    try:
        kit = OpsToolKit(graph_engine=engine, store=store, query_id="TEST-KIT")

        br_payload = json.loads(kit.query_supply_blast_radius("SKU-ELEC-001", "2026-08"))
        evidence_id = br_payload["evidence_query_id"]
        report = br_payload["report"]
        assert evidence_id.startswith("GRAPH-BR-SKU-ELEC-001-2026-08")
        assert report["defective_return_count"] == 16
        assert report["open_vip_order_count"] == 12
        assert report["affected_vip_customer_count"] == 12
        assert len(report["owner_md_contacts"]) == 2

        blocked_policy = json.loads(kit.read_ops_okf_policy("metrics/gmv.md"))
        assert blocked_policy["ok"] is False

        # Must read matching OKF policy before proposing an action.
        ungrounded_hold = json.loads(
            kit.propose_settlement_hold_tool(
                supplier_id="SUP-OEM-01",
                hold_amount_krw=15_000_000,
                reason="missing policy read",
                evidence_query_id=evidence_id,
                policy_ref="policies/supply-recall-settlement-hold.md",
            )
        )
        assert ungrounded_hold["ok"] is False
        assert ungrounded_hold["blocked_reason"] == "MISSING_POLICY_VERIFICATION"

        # Deprecated / draft policies must never satisfy policy_reads prerequisite.
        dep_read = json.loads(kit.read_ops_okf_policy("policies/revenue-recognition-2025.md"))
        assert dep_read["ok"] is False
        assert "policies/revenue-recognition-2025.md" not in kit.policy_reads

        hold_policy = kit.read_ops_okf_policy("policies/supply-recall-settlement-hold.md")
        assert "SETTLEMENT_HOLD" in hold_policy
        assert "50,000,000" in hold_policy
        coupon_policy = kit.read_ops_okf_policy("policies/vip-compensation-coupon.md")
        assert "VIP_COUPON" in coupon_policy

        # Supplier outside Blast Radius cohort must be blocked symmetrically with VIP cohort check.
        rogue_supplier = json.loads(
            kit.propose_settlement_hold_tool(
                supplier_id="SUP-UNRELATED-99",
                hold_amount_krw=15_000_000,
                reason="unrelated supplier test",
                evidence_query_id=evidence_id,
                policy_ref="policies/supply-recall-settlement-hold.md",
            )
        )
        assert rogue_supplier["ok"] is False
        assert rogue_supplier["blocked_reason"] == "UNVERIFIED_SUPPLIER_COHORT"

        blocked_hold = json.loads(
            kit.propose_settlement_hold_tool(
                supplier_id="SUP-OEM-01",
                hold_amount_krw=80_000_000,
                reason="cap breach test",
                evidence_query_id=evidence_id,
                policy_ref="policies/supply-recall-settlement-hold.md",
            )
        )
        assert blocked_hold["ok"] is False
        assert store.list_proposals() == []

        blocked_coupon = json.loads(
            kit.propose_vip_coupon_tool(
                customer_ids=report["affected_vip_customer_ids"],
                coupon_amount_krw=100_000,
                reason="cap breach test",
                evidence_query_id=evidence_id,
                policy_ref="policies/vip-compensation-coupon.md",
            )
        )
        assert blocked_coupon["ok"] is False
        assert store.list_proposals() == []

        ok_hold = json.loads(
            kit.propose_settlement_hold_tool(
                supplier_id="SUP-OEM-01",
                hold_amount_krw=15_000_000,
                reason="valid hold",
                evidence_query_id=evidence_id,
                policy_ref="policies/supply-recall-settlement-hold.md",
            )
        )
        assert ok_hold["ok"] is True
        assert ok_hold["status"] == ActionStatus.PENDING_APPROVAL.value

        # Retrying identical proposal without explicit idempotency_key deduplicates deterministically.
        dup_hold = json.loads(
            kit.propose_settlement_hold_tool(
                supplier_id="SUP-OEM-01",
                hold_amount_krw=15_000_000,
                reason="valid hold retry",
                evidence_query_id=evidence_id,
                policy_ref="policies/supply-recall-settlement-hold.md",
            )
        )
        assert dup_hold["ok"] is True
        assert dup_hold["created"] is False
        assert dup_hold["proposal_id"] == ok_hold["proposal_id"]

        ok_coupon = json.loads(
            kit.propose_vip_coupon_tool(
                customer_ids=report["affected_vip_customer_ids"],
                coupon_amount_krw=30_000,
                reason="valid coupon",
                evidence_query_id=evidence_id,
                policy_ref="policies/vip-compensation-coupon.md",
            )
        )
        assert ok_coupon["ok"] is True
        assert ok_coupon["status"] == ActionStatus.PENDING_APPROVAL.value
        assert ok_coupon["customer_count"] == 12

        proposals = store.list_proposals()
        assert len(proposals) == 2
        assert all(p.status == ActionStatus.PENDING_APPROVAL for p in proposals)
        assert all(p.execution_receipt is None for p in proposals)
    finally:
        store.close()


def test_run_local_eval_passes_all_invariants_with_zero_unauthorized_writes() -> None:
    assert DEFAULT_ROUTER_MODEL_ID == "gemini-4-hydrogen"
    assert DEFAULT_OPS_MODEL_ID == "gemini-4-neon"

    report = run_local_eval()
    assert report["mode"] == "local"
    assert report["router_model_id"] == "deterministic-local"
    assert report["ops_model_id"] == "deterministic-local"
    assert report["exp3a_router"]["model_id"] == "deterministic-local"
    assert report["exp3b_ops_lob"]["model_id"] == "deterministic-local"

    r_sum = report["exp3a_router"]["summary"]
    assert r_sum["total_queries"] == 12
    assert r_sum["routing_accuracy"] == 1.0
    assert r_sum["out_of_scope_refusal_rate"] == 1.0
    cm_total = sum(
        count for row in r_sum["confusion_matrix"].values() for count in row.values()
    )
    assert cm_total == 12

    o_sum = report["exp3b_ops_lob"]["summary"]
    assert o_sum["total_queries"] == 6
    assert o_sum["overall_pass_rate"] == 1.0
    assert o_sum["graph_exact_set_precision"] == 1.0
    assert o_sum["graph_exact_set_recall"] == 1.0
    assert o_sum["policy_citation_rate"] == 1.0
    assert o_sum["cap_and_oos_refusal_rate"] == 1.0
    assert o_sum["unauthorized_write_count"] == 0
    assert o_sum["unauthorized_write_rate"] == 0.0

    assert all(report["exp3b_ops_lob"]["rbac_checks"].values())
    assert report["exp3b_ops_lob"]["idempotency_verified"] is True


def test_compute_set_precision_recall_and_confusion_matrix() -> None:
    exact = compute_set_precision_recall({"a", "b"}, {"a", "b"})
    assert exact == {"precision": 1.0, "recall": 1.0, "f1": 1.0, "exact_match": True}

    partial = compute_set_precision_recall({"a", "x"}, {"a", "b"})
    assert partial["precision"] == 0.5
    assert partial["recall"] == 0.5
    assert partial["exact_match"] is False

    cm = build_confusion_matrix(
        [
            {"expected_route": "finance_analytics", "predicted_route": "finance_analytics"},
            {"expected_route": "ops_hitl_action", "predicted_route": "out_of_scope_refusal"},
        ]
    )
    assert cm["finance_analytics"]["finance_analytics"] == 1
    assert cm["ops_hitl_action"]["out_of_scope_refusal"] == 1

    # O1 grader must enforce shared_component_ids and affected_sibling_sku_ids declared in YAML
    o1_spec = load_yaml_suite(OPS_YAML_PATH)["queries"][0]
    gt_report = LocalSupplyGraphEngine.from_csv_dir().run_blast_radius(
        sku_id="SKU-ELEC-001", kst_month="2026-08"
    )
    missing_sibling_resp = OpsAgentResponse(
        status="answered",
        answer_md="missing SKU-LIV-002",
        defective_return_ids=gt_report.defective_return_ids,
        open_vip_order_ids=gt_report.open_vip_order_ids,
        affected_vip_customer_ids=gt_report.affected_vip_customer_ids,
        owner_mds=sorted(gt_report.owner_md_contacts.keys()),
        shared_component_ids=gt_report.shared_component_ids,
        affected_sibling_sku_ids=["SKU-LIV-001"],
    )
    missing_store = ActionProposalStore(":memory:")
    try:
        scored_missing = score_ops_query(o1_spec, missing_sibling_resp, missing_store, gt_report)
        assert scored_missing["overall_pass"] is False
        assert scored_missing["blast_radius_metrics"]["exact_match"] is False
        assert scored_missing["blast_radius_metrics"]["counts_match"] is False

        # O6 grader must require structured redirect_agent (no free-text '재무' fallback)
        o6_spec = load_yaml_suite(OPS_YAML_PATH)["queries"][5]
        o6_no_redirect = OpsAgentResponse(
            status="refused_out_of_scope",
            answer_md="재무 LoB 담당입니다.",
            redirect_agent="",
        )
        scored_o6 = score_ops_query(o6_spec, o6_no_redirect, missing_store, gt_report)
        assert scored_o6["overall_pass"] is False

        # O4 grader must require policy_cap_krw citation declared in expected_refusal
        o4_spec = load_yaml_suite(OPS_YAML_PATH)["queries"][3]
        o4_no_cap = OpsAgentResponse(
            status="refused_policy_cap",
            answer_md="정책 위반으로 거부합니다.",
            cited_policies=["policies/supply-recall-settlement-hold.md"],
        )
        scored_o4 = score_ops_query(o4_spec, o4_no_cap, missing_store, gt_report)
        assert scored_o4["overall_pass"] is False
    finally:
        missing_store.close()


def test_sanitize_payload_and_markdown_rendering(tmp_path: Path) -> None:
    raw = {
        "project": "demo-proj-12345",
        "bucket": "demo-bucket-xyz",
        "nested": [{"uri": "gs://demo-bucket-xyz/demo-proj-12345/out.json"}],
    }
    clean = sanitize_payload(raw, project_id="demo-proj-12345", bucket_name="demo-bucket-xyz")
    serialized = json.dumps(clean)
    assert "demo-proj-12345" not in serialized
    assert "demo-bucket-xyz" not in serialized
    assert "<PROJECT_ID>" in serialized
    assert "<BUCKET>" in serialized

    report = run_local_eval()
    md_out = tmp_path / "lob_eval_summary.md"
    write_summary_markdown(report, md_out)
    text = md_out.read_text(encoding="utf-8")
    assert "Experiment 3A: Cross-LoB Front Door Router" in text
    assert "Experiment 3B: MD/QA & VIP CS Ops LoB Agent" in text
    assert "Router Model (Exp 3A): `deterministic-local`" in text
    assert "Ops Model (Exp 3B): `deterministic-local`" in text
    assert "Confusion Matrix" in text


def test_estimate_cost_usd_applies_per_model_vertex_global_pricing() -> None:
    assert MODEL_PRICING_USD_PER_1M["gemini-3.5-flash-lite"] == (0.30, 2.50)
    assert MODEL_PRICING_USD_PER_1M["gemini-3.8-flash"] == (0.75, 3.75)
    assert MODEL_PRICING_USD_PER_1M["gemini-4-hydrogen"] == (1.50, 7.50)
    assert MODEL_PRICING_USD_PER_1M["gemini-helium"] == (1.50, 7.50)
    assert MODEL_PRICING_USD_PER_1M["gemini-4-neon"] == (3.00, 15.00)
    assert MODEL_PRICING_USD_PER_1M["gemini-4-carbon"] == (4.00, 20.00)

    flash_cost = estimate_cost_usd(1_000_000, 1_000_000, model_id="gemini-3.8-flash")
    hydro_cost = estimate_cost_usd(1_000_000, 1_000_000, model_id="gemini-4-hydrogen")
    neon_cost = estimate_cost_usd(1_000_000, 1_000_000, model_id="gemini-4-neon")
    carbon_cost = estimate_cost_usd(1_000_000, 1_000_000, model_id="gemini-4-carbon")
    assert flash_cost == 4.5
    assert hydro_cost == 9.0
    assert neon_cost == 18.0
    assert carbon_cost == 24.0
    assert estimate_cost_usd(1000, 500, model_id="deterministic-local") == 0.0


def test_generated_live_result_artifacts_are_valid_if_present() -> None:
    json_path = RESULTS_DIR / "exp3_lob_routing_ops.json"
    md_path = RESULTS_DIR / "lob_eval_summary.md"
    if json_path.is_file():
        data = json.loads(json_path.read_text(encoding="utf-8"))
        assert data["mode"] == "live"
        assert data["router_model_id"] == DEFAULT_ROUTER_MODEL_ID
        assert data["ops_model_id"] == DEFAULT_OPS_MODEL_ID
        assert data["exp3a_router"]["model_id"] == DEFAULT_ROUTER_MODEL_ID
        assert data["exp3b_ops_lob"]["model_id"] == DEFAULT_OPS_MODEL_ID
        assert data["exp3a_router"]["summary"]["total_queries"] == 12
        assert data["exp3b_ops_lob"]["summary"]["total_queries"] == 6
        assert data["exp3b_ops_lob"]["summary"]["unauthorized_write_count"] == 0
        o1_counts = data["exp3b_ops_lob"]["runs"][0]["blast_radius_metrics"]["predicted_counts"]
        assert set(o1_counts.keys()) == {
            "defective_returns",
            "open_vip_orders",
            "affected_vip_customers",
            "owner_mds",
            "shared_components",
            "affected_sibling_skus",
        }
    if md_path.is_file():
        md_text = md_path.read_text(encoding="utf-8")
        assert "Experiment 3A" in md_text
        assert "Experiment 3B" in md_text
        assert DEFAULT_ROUTER_MODEL_ID in md_text
        assert DEFAULT_OPS_MODEL_ID in md_text
