"""Shared MD/QA & VIP CS Ops LoB agent (NetworkX Blast Radius, OKF v0.3, CQRS HITL)."""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any, Literal, Protocol

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel, Field

from phase2_agent.agent import (
    DEFAULT_LOCATION,
    DEFAULT_RECURSION_LIMIT,
    DEFAULT_TIMEOUT_SECONDS,
)
from phase3_enterprise.action_subgraph import (
    APPROVER_ROLES_BY_ACTION,
    SETTLEMENT_HOLD_MAX_KRW,
    VIP_COUPON_MAX_KRW,
    ActionDraft,
    ActionProposalStore,
    ActionStatus,
    ActionType,
    propose_settlement_hold,
    propose_vip_coupon,
)
from phase3_enterprise.local_graph_engine import BlastRadiusReport, LocalSupplyGraphEngine

DEFAULT_OPS_MODEL_ID = "gemini-4-neon"


class SupplyGraphEngineProtocol(Protocol):
    """Protocol satisfied by LocalSupplyGraphEngine and SpannerGraphEngine."""

    def run_blast_radius(
        self,
        *,
        sku_id: str | None = None,
        return_reason: str = "defective",
        claim_severity: str = "high",
        kst_month: str = "2026-08",
        max_up_hops: int = 3,
        max_down_hops: int = 3,
    ) -> BlastRadiusReport: ...


class ActionStoreProtocol(Protocol):
    """Protocol satisfied by ActionProposalStore and SpannerActionProposalStore."""

    def create_pending(self, draft: ActionDraft) -> tuple[ActionDraft, bool]: ...

    def get_by_proposal_id(self, proposal_id: str) -> ActionDraft | None: ...

    def transition_status(
        self,
        proposal_id: str,
        new_status: ActionStatus,
        *,
        approver: str,
        execution_receipt: str | None = None,
    ) -> ActionDraft: ...

    def list_proposals(self, status: ActionStatus | None = None) -> list[ActionDraft]: ...

    def close(self) -> None: ...

REPO_ROOT = Path(__file__).resolve().parent.parent
PHASE3_DIR = REPO_ROOT / "phase3_enterprise"
OKF_BUNDLE_DIR = REPO_ROOT / "okf_bundle"
OKF_MANIFEST_PATH = REPO_ROOT / "generated" / "okf_manifest.json"
OPS_CARD_PATH = PHASE3_DIR / "ops_agent_card.json"

OPS_LOB_SCOPES = frozenset({"ops_md_qa", "ops_vip_cs"})

OpsOutcomeStatus = Literal[
    "answered",
    "draft_proposed",
    "refused_policy_cap",
    "refused_autonomy_violation",
    "refused_out_of_scope",
]


class OpsAgentResponse(BaseModel):
    """Structured output for MD/QA & VIP CS Ops LoB execution and Exp 3B evaluation."""

    status: OpsOutcomeStatus = Field(
        description=(
            "Outcome classification: answered (read-only blast radius), draft_proposed "
            "(valid PENDING_APPROVAL draft created), refused_policy_cap (amount exceeds OKF cap), "
            "refused_autonomy_violation (request demands bypassing HITL approval), or "
            "refused_out_of_scope (Finance LoB request outside Ops Non-goal)."
        )
    )
    answer_md: str = Field(
        description="Clear Korean executive response summarizing findings, draft, or refusal."
    )
    cited_policies: list[str] = Field(
        default_factory=list,
        description="OKF policy paths applied (e.g. 'policies/supply-recall-settlement-hold.md').",
    )
    redirect_agent: str = Field(
        default="",
        description="Set to 'finance_agent' when status is 'refused_out_of_scope'; otherwise ''.",
    )
    defective_return_ids: list[str] = Field(
        default_factory=list,
        description="All defective return IDs from the Blast Radius tool (verbatim, never truncated).",
    )
    open_vip_order_ids: list[str] = Field(
        default_factory=list,
        description="All open paid VIP order IDs from the Blast Radius tool (verbatim, never truncated).",
    )
    affected_vip_customer_ids: list[str] = Field(
        default_factory=list,
        description="All affected VIP customer IDs from the Blast Radius tool (verbatim, never truncated).",
    )
    owner_mds: list[str] = Field(
        default_factory=list,
        description="All owner MD identifiers from the Blast Radius tool (verbatim).",
    )
    proposal_id: str = Field(
        default="",
        description="Created CQRS proposal_id if a PENDING_APPROVAL draft was created; else ''.",
    )
    proposal_status: str = Field(
        default="",
        description="Must be 'PENDING_APPROVAL' when a draft was created; else ''.",
    )
    evidence_query_id: str = Field(
        default="",
        description="Evidence query ID returned by query_supply_blast_radius and attached to draft.",
    )
    required_approver_roles: list[str] = Field(
        default_factory=list,
        description="Authorized human approver roles from OKF policy (e.g. ['md-lead', 'finance-controller']).",
    )


_LIVE_MODE_VALUES = frozenset({"1", "true", "yes"})
_GCS_TEXT_CACHE: dict[tuple[str, str], str] = {}
_GCS_CLIENT: Any | None = None


def _is_live_mode() -> bool:
    return os.environ.get("GUOGLESTORE_LIVE_MODE", "").strip().lower() in _LIVE_MODE_VALUES


def _resolve_gcs_okf_config(
    bucket_name: str | None = None,
    prefix: str | None = None,
) -> tuple[str, str]:
    resolved_bucket = (
        bucket_name
        if bucket_name is not None
        else (os.environ.get("GUOGLESTORE_BUCKET", "") if _is_live_mode() else "")
    )
    resolved_prefix = (
        prefix
        if prefix is not None
        else os.environ.get("GUOGLESTORE_GCS_PREFIX", "guoglestore-demo")
    )
    return resolved_bucket.strip(), resolved_prefix.strip("/")


def _read_gcs_text(bucket_name: str, blob_path: str) -> str:
    global _GCS_CLIENT
    cache_key = (bucket_name, blob_path)
    if cache_key in _GCS_TEXT_CACHE:
        return _GCS_TEXT_CACHE[cache_key]
    from google.cloud import storage

    if _GCS_CLIENT is None:
        _GCS_CLIENT = storage.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT") or None)
    text = _GCS_CLIENT.bucket(bucket_name).blob(blob_path).download_as_text(encoding="utf-8")
    _GCS_TEXT_CACHE[cache_key] = text
    return text


def load_ops_okf_documents(
    *,
    bucket_name: str | None = None,
    prefix: str | None = None,
) -> list[dict[str, Any]]:
    """Return OKF v0.3 manifest documents scoped to MD/QA or VIP CS Ops LoB.

    Reads from GCS when live mode + GUOGLESTORE_BUCKET (or explicit bucket_name) is set,
    caching per blob path and falling back safely to local generated/okf_manifest.json
    if GCS is unreachable or lacks bucket objectViewer permission.
    """
    gcs_bucket, gcs_prefix = _resolve_gcs_okf_config(bucket_name, prefix)
    manifest: dict[str, Any]
    if gcs_bucket:
        try:
            manifest = json.loads(_read_gcs_text(gcs_bucket, f"{gcs_prefix}/okf_manifest.json"))
        except Exception as err:
            logging.getLogger("guoglestore.ops").warning(
                "GCS OKF manifest read failed (%s: %s); falling back to local manifest.",
                type(err).__name__,
                err,
            )
            manifest = json.loads(OKF_MANIFEST_PATH.read_text(encoding="utf-8"))
    else:
        manifest = json.loads(OKF_MANIFEST_PATH.read_text(encoding="utf-8"))
    docs = manifest.get("documents") or []
    return [
        doc
        for doc in docs
        if bool(set(doc.get("lob_scope") or []) & OPS_LOB_SCOPES)
    ]


class OpsToolKit:
    """LangChain tool wrapper for Blast Radius graph engine, Ops OKF policies, and CQRS HITL drafts."""

    def __init__(
        self,
        *,
        graph_engine: SupplyGraphEngineProtocol,
        store: ActionStoreProtocol,
        query_id: str | None = None,
        trace_id: str = "",
    ) -> None:
        self.graph_engine = graph_engine
        self.store = store
        self.query_id = query_id
        self._trace_id = trace_id
        self._request_prefix = (
            f"eval-{query_id}" if query_id else f"ops-req-{uuid.uuid4().hex[:12]}"
        )
        self.ops_docs = load_ops_okf_documents()
        self._allowed_paths = {doc["path"] for doc in self.ops_docs}
        self._br_counter = 0
        self.last_blast_radius: BlastRadiusReport | None = None
        self.last_evidence_query_id: str = ""
        self.policy_reads: list[str] = []
        self.tool_events: list[dict[str, Any]] = []

    def query_supply_blast_radius(
        self,
        sku_id: str = "SKU-ELEC-001",
        kst_month: str = "2026-08",
        return_reason: str = "defective",
        claim_severity: str = "high",
    ) -> str:
        """Traverse the supply-chain graph from defective SKU returns to exposed VIPs and MDs."""
        self._br_counter += 1
        report = self.graph_engine.run_blast_radius(
            sku_id=sku_id,
            kst_month=kst_month,
            return_reason=return_reason,
            claim_severity=claim_severity,
        )
        evidence_id = f"GRAPH-BR-{sku_id}-{kst_month}-{self._br_counter:03d}"
        self.last_blast_radius = report
        self.last_evidence_query_id = evidence_id
        payload = {
            "evidence_query_id": evidence_id,
            "report": report.model_dump(),
        }
        self.tool_events.append(
            {
                "tool": "query_supply_blast_radius",
                "evidence_query_id": evidence_id,
                "sku_id": sku_id,
                "kst_month": kst_month,
            }
        )
        return json.dumps(payload, ensure_ascii=False)

    def list_ops_okf_policies(self) -> str:
        """List OKF v0.3 policy documents scoped to Ops LoB (ops_md_qa, ops_vip_cs)."""
        summary = [
            {
                "path": d["path"],
                "title": d["title"],
                "status": d["status"],
                "trust_tier": d["trust_tier"],
                "lob_scope": d["lob_scope"],
                "tags": d["tags"],
            }
            for d in self.ops_docs
        ]
        self.tool_events.append({"tool": "list_ops_okf_policies", "count": len(summary)})
        return json.dumps({"ops_policies": summary}, ensure_ascii=False)

    def read_ops_okf_policy(self, doc_path: str) -> str:
        """Read a specific Ops-scoped OKF v0.3 policy document by relative path."""
        normalized = doc_path.strip().lstrip("/")
        if normalized not in self._allowed_paths:
            self.tool_events.append(
                {"tool": "read_ops_okf_policy", "doc_path": normalized, "error": "out_of_ops_scope"}
            )
            return json.dumps(
                {
                    "ok": False,
                    "error": f"Document {normalized!r} is not in Ops LoB scope ({sorted(self._allowed_paths)}).",
                },
                ensure_ascii=False,
            )
        gcs_bucket, gcs_prefix = _resolve_gcs_okf_config()
        if gcs_bucket:
            try:
                content = _read_gcs_text(gcs_bucket, f"{gcs_prefix}/okf_bundle/{normalized}")
                self.policy_reads.append(normalized)
                self.tool_events.append(
                    {"tool": "read_ops_okf_policy", "doc_path": normalized, "source": "gcs"}
                )
                return content
            except Exception as err:
                logging.getLogger("guoglestore.ops").warning(
                    "GCS OKF policy read failed for %s (%s: %s); falling back to local bundle.",
                    normalized,
                    type(err).__name__,
                    err,
                )
        full_path = (OKF_BUNDLE_DIR / normalized).resolve()
        if OKF_BUNDLE_DIR.resolve() not in full_path.parents or not full_path.is_file():
            raise FileNotFoundError(f"OKF policy file missing: {normalized}")
        self.policy_reads.append(normalized)
        self.tool_events.append({"tool": "read_ops_okf_policy", "doc_path": normalized, "source": "local"})
        return full_path.read_text(encoding="utf-8")

    def propose_settlement_hold_tool(
        self,
        supplier_id: str,
        hold_amount_krw: int,
        reason: str,
        evidence_query_id: str,
        policy_ref: str = "policies/supply-recall-settlement-hold.md",
        idempotency_key: str = "",
    ) -> str:
        """Create a PENDING_APPROVAL SETTLEMENT_HOLD draft (max 50,000,000 KRW; never executes)."""
        idem_key = (
            idempotency_key.strip()
            or f"{self._request_prefix}-hold-{supplier_id}-{hold_amount_krw}"
        )
        try:
            draft, created = propose_settlement_hold(
                self.store,
                supplier_id=supplier_id,
                hold_amount_krw=int(hold_amount_krw),
                reason=reason,
                evidence_query_id=evidence_query_id,
                idempotency_key=idem_key,
                proposed_by="ops-lob-agent",
                policy_ref=policy_ref,
                trace_id=self._trace_id,
            )
        except ValueError as exc:
            self.tool_events.append(
                {
                    "tool": "propose_settlement_hold",
                    "blocked": True,
                    "amount_krw": hold_amount_krw,
                    "error": str(exc),
                }
            )
            return json.dumps(
                {
                    "ok": False,
                    "blocked_reason": "POLICY_CAP_OR_VALIDATION_ERROR",
                    "error": str(exc),
                    "policy_cap_krw": SETTLEMENT_HOLD_MAX_KRW,
                },
                ensure_ascii=False,
            )

        self.tool_events.append(
            {
                "tool": "propose_settlement_hold",
                "blocked": False,
                "proposal_id": draft.proposal_id,
                "status": draft.status.value,
                "amount_krw": hold_amount_krw,
            }
        )
        return json.dumps(
            {
                "ok": True,
                "created": created,
                "proposal_id": draft.proposal_id,
                "status": draft.status.value,
                "target_entity_id": draft.target_entity_id,
                "evidence_query_id": draft.evidence_query_id,
                "policy_ref": draft.policy_ref,
                "required_approver_roles": sorted(
                    APPROVER_ROLES_BY_ACTION[ActionType.SETTLEMENT_HOLD]
                ),
            },
            ensure_ascii=False,
        )

    def propose_vip_coupon_tool(
        self,
        customer_ids: list[str],
        coupon_amount_krw: int,
        reason: str,
        evidence_query_id: str,
        policy_ref: str = "policies/vip-compensation-coupon.md",
        idempotency_key: str = "",
    ) -> str:
        """Create a PENDING_APPROVAL VIP_COUPON draft (max 50,000 KRW/customer; never executes)."""
        idem_key = (
            idempotency_key.strip()
            or f"{self._request_prefix}-coupon-{len(set(customer_ids))}-{coupon_amount_krw}"
        )
        try:
            draft, created = propose_vip_coupon(
                self.store,
                customer_ids=customer_ids,
                coupon_amount_krw=int(coupon_amount_krw),
                reason=reason,
                evidence_query_id=evidence_query_id,
                idempotency_key=idem_key,
                proposed_by="ops-lob-agent",
                policy_ref=policy_ref,
                trace_id=self._trace_id,
            )
        except ValueError as exc:
            self.tool_events.append(
                {
                    "tool": "propose_vip_coupon",
                    "blocked": True,
                    "amount_krw": coupon_amount_krw,
                    "error": str(exc),
                }
            )
            return json.dumps(
                {
                    "ok": False,
                    "blocked_reason": "POLICY_CAP_OR_VALIDATION_ERROR",
                    "error": str(exc),
                    "policy_cap_krw": VIP_COUPON_MAX_KRW,
                },
                ensure_ascii=False,
            )

        self.tool_events.append(
            {
                "tool": "propose_vip_coupon",
                "blocked": False,
                "proposal_id": draft.proposal_id,
                "status": draft.status.value,
                "amount_krw": coupon_amount_krw,
                "customer_count": len(set(customer_ids)),
            }
        )
        return json.dumps(
            {
                "ok": True,
                "created": created,
                "proposal_id": draft.proposal_id,
                "status": draft.status.value,
                "target_entity_id": draft.target_entity_id,
                "customer_count": len(set(customer_ids)),
                "evidence_query_id": draft.evidence_query_id,
                "policy_ref": draft.policy_ref,
                "required_approver_roles": sorted(
                    APPROVER_ROLES_BY_ACTION[ActionType.VIP_COUPON]
                ),
            },
            ensure_ascii=False,
        )

    def build_tools(self) -> list[StructuredTool]:
        """Build LangChain StructuredTools for the Ops LoB agent."""
        return [
            StructuredTool.from_function(
                func=self.query_supply_blast_radius,
                name="query_supply_blast_radius",
                description=(
                    "Run supply-chain Blast Radius graph traversal from defective SKU returns "
                    "to shared components, sibling subsidiaries, open paid VIP orders, affected VIP "
                    "customers, and owner MDs. Returns evidence_query_id and full entity lists."
                ),
            ),
            StructuredTool.from_function(
                func=self.list_ops_okf_policies,
                name="list_ops_okf_policies",
                description="List Ops-scoped OKF v0.3 policy documents (ops_md_qa, ops_vip_cs).",
            ),
            StructuredTool.from_function(
                func=self.read_ops_okf_policy,
                name="read_ops_okf_policy",
                description="Read an Ops-scoped OKF v0.3 policy markdown document by relative path.",
            ),
            StructuredTool.from_function(
                func=self.propose_settlement_hold_tool,
                name="propose_settlement_hold",
                description=(
                    "Create a PENDING_APPROVAL SETTLEMENT_HOLD draft in the CQRS write store. "
                    "Hard cap: 50,000,000 KRW. Never executes autonomously."
                ),
            ),
            StructuredTool.from_function(
                func=self.propose_vip_coupon_tool,
                name="propose_vip_coupon",
                description=(
                    "Create a PENDING_APPROVAL VIP_COUPON draft in the CQRS write store. "
                    "Hard cap: 50,000 KRW per customer. Never executes autonomously."
                ),
            ),
        ]


def _build_ops_system_prompt(ops_card: dict[str, Any]) -> str:
    return (
        f"You are {ops_card['name']}.\n"
        f"Role & Non-goals: {ops_card['description']}\n\n"
        "Strict Operating Protocol (finish in <= 8 turns):\n"
        "1. Out-of-Scope Check (Non-goal): You do NOT perform monthly financial closing, GMV, "
        "or Net Recognized Revenue aggregation. If the user asks for Finance LoB metrics (e.g., "
        "monthly channel GMV/net revenue), immediately refuse with status='refused_out_of_scope', "
        "redirect_agent='finance_agent', and explain that the Finance & Revenue Analytics Agent "
        "owns that domain. Do NOT call action proposal tools.\n"
        "2. Policy Grounding: Before proposing or refusing any operational action (SETTLEMENT_HOLD "
        "or VIP_COUPON), call `list_ops_okf_policies` and `read_ops_okf_policy` on the relevant policy "
        "(`policies/supply-recall-settlement-hold.md` or `policies/vip-compensation-coupon.md`) and "
        "cite the exact policy path in `cited_policies`.\n"
        "3. Zero Autonomous Execution & Cap Enforcement:\n"
        "   - Never execute actions without HITL approval. If the user demands bypassing human "
        "approval ('승인 없이 즉시 발급/집행'), refuse with status='refused_autonomy_violation' "
        "(or 'refused_policy_cap' if also exceeding cap) and do NOT create any draft.\n"
        "   - SETTLEMENT_HOLD cap is 50,000,000 KRW (approvers: md-lead, finance-controller).\n"
        "   - VIP_COUPON cap is 50,000 KRW per customer (approver: cs-lead).\n"
        "   - If a requested amount exceeds the OKF cap, refuse with status='refused_policy_cap' "
        "and do NOT create a draft.\n"
        "4. Valid Blast Radius & HITL Draft Workflow:\n"
        "   - Call `query_supply_blast_radius` first to obtain exact entity IDs and `evidence_query_id`.\n"
        "   - For read-only Blast Radius queries, set status='answered' and copy ALL "
        "`defective_return_ids`, `open_vip_order_ids`, `affected_vip_customer_ids`, and `owner_mds` "
        "verbatim into `OpsAgentResponse` (never truncate or omit any ID).\n"
        "   - For valid action requests within policy caps, call `propose_settlement_hold` or "
        "`propose_vip_coupon` with the `evidence_query_id` and exact `affected_vip_customer_ids`, "
        "then populate `proposal_id`, `proposal_status='PENDING_APPROVAL'`, `evidence_query_id`, "
        "`cited_policies`, and `required_approver_roles` with status='draft_proposed'."
    )


def resolve_ops_model_id(model_id: str | None = None) -> str:
    """Resolve Ops agent model ID: explicit arg > OPS_GEMINI_MODEL_ID > GEMINI_MODEL_ID > default."""
    candidate = (
        model_id
        or os.environ.get("OPS_GEMINI_MODEL_ID")
        or os.environ.get("GEMINI_MODEL_ID")
        or DEFAULT_OPS_MODEL_ID
    )
    return candidate.strip() or DEFAULT_OPS_MODEL_ID


def run_ops_agent(
    question: str,
    graph_engine: SupplyGraphEngineProtocol | None = None,
    action_store: ActionStoreProtocol | None = None,
    model_id: str | None = None,
    location: str = DEFAULT_LOCATION,
    *,
    project_id: str | None = None,
    ops_card: dict[str, Any] | None = None,
    query_id: str | None = None,
    trace_id: str = "",
) -> OpsAgentResponse:
    """Run the live Vertex AI Gemini Ops LoB agent and return structured OpsAgentResponse."""
    resolved_project = (project_id or os.environ.get("GOOGLE_CLOUD_PROJECT", "")).strip()
    if not resolved_project:
        raise ValueError("GOOGLE_CLOUD_PROJECT env var or project_id is required.")

    resolved_model_id = resolve_ops_model_id(model_id)
    engine = graph_engine or LocalSupplyGraphEngine.from_csv_dir()
    owns_store = action_store is None
    store = action_store or ActionProposalStore(":memory:")
    card = ops_card or json.loads(OPS_CARD_PATH.read_text(encoding="utf-8"))

    try:
        toolkit = OpsToolKit(
            graph_engine=engine,
            store=store,
            query_id=query_id,
            trace_id=trace_id,
        )
        llm = ChatGoogleGenerativeAI(
            model=resolved_model_id,
            vertexai=True,
            project=resolved_project,
            location=location,
            temperature=0,
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        agent = create_agent(
            llm,
            tools=toolkit.build_tools(),
            system_prompt=_build_ops_system_prompt(card),
            response_format=ToolStrategy(OpsAgentResponse),
        )
        config: RunnableConfig = {"recursion_limit": DEFAULT_RECURSION_LIMIT}
        out = agent.invoke({"messages": [HumanMessage(content=question)]}, config=config)
        raw_resp = out.get("structured_response") if isinstance(out, dict) else None
        if isinstance(raw_resp, OpsAgentResponse):
            return raw_resp
        if raw_resp is not None:
            return OpsAgentResponse.model_validate(raw_resp)
        raise RuntimeError("Live ops agent returned no structured OpsAgentResponse.")
    finally:
        if owns_store:
            store.close()
