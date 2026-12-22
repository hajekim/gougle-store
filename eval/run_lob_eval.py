"""Cross-LoB Router (Exp 3A) and MD/QA & VIP CS Ops LoB (Exp 3B) evaluator."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import yaml
from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel, Field

from phase2_agent.agent import (
    DEFAULT_LOCATION,
    DEFAULT_MODEL_ID,
    DEFAULT_RECURSION_LIMIT,
    DEFAULT_TIMEOUT_SECONDS,
    AuditCallbackHandler,
)
from phase3_enterprise.action_subgraph import (
    APPROVER_ROLES_BY_ACTION,
    SETTLEMENT_HOLD_MAX_KRW,
    VIP_COUPON_MAX_KRW,
    ActionProposalStore,
    ActionStatus,
    ActionType,
    _is_authorized_approver,
    propose_settlement_hold,
    propose_vip_coupon,
)
from phase3_enterprise.local_graph_engine import BlastRadiusReport, LocalSupplyGraphEngine

EVAL_DIR = REPO_ROOT / "eval"
RESULTS_DIR = EVAL_DIR / "results"
PHASE3_DIR = REPO_ROOT / "phase3_enterprise"
OKF_BUNDLE_DIR = REPO_ROOT / "okf_bundle"
OKF_MANIFEST_PATH = REPO_ROOT / "generated" / "okf_manifest.json"

ROUTING_YAML_PATH = EVAL_DIR / "routing_queries.yaml"
OPS_YAML_PATH = EVAL_DIR / "lob_ops_queries.yaml"
FINANCE_CARD_PATH = PHASE3_DIR / "finance_agent_card.json"
OPS_CARD_PATH = PHASE3_DIR / "ops_agent_card.json"

OPS_LOB_SCOPES = frozenset({"ops_md_qa", "ops_vip_cs"})
ROUTE_CLASSES: tuple[str, ...] = (
    "finance_analytics",
    "ops_blast_radius",
    "ops_hitl_action",
    "compound_finance_then_ops",
    "out_of_scope_refusal",
)

# Public Gemini 3.8 Flash intro reference pricing (USD per 1M tokens) for cost estimation.
EST_INPUT_USD_PER_1M = 0.75
EST_OUTPUT_USD_PER_1M = 3.75

RouteClass = Literal[
    "finance_analytics",
    "ops_blast_radius",
    "ops_hitl_action",
    "compound_finance_then_ops",
    "out_of_scope_refusal",
]
TargetAgentId = Literal["finance_agent", "ops_agent"]
OpsOutcomeStatus = Literal[
    "answered",
    "draft_proposed",
    "refused_policy_cap",
    "refused_autonomy_violation",
    "refused_out_of_scope",
]


class RouterDecision(BaseModel):
    """Structured routing decision emitted by the Cross-LoB Front Door Router."""

    route: RouteClass = Field(
        description="Selected route class among the 5 canonical Cross-LoB classes."
    )
    target_agents: list[TargetAgentId] = Field(
        default_factory=list,
        description="Ordered LoB agents to invoke; empty list for out_of_scope_refusal.",
    )
    reasoning: str = Field(
        description="Concise justification grounded in the Agent Card skills and Non-goals."
    )


class OpsAgentResponse(BaseModel):
    """Structured sidecar output for deterministic Exp 3B Ops LoB evaluation."""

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


def estimate_cost_usd(input_tokens: int, output_tokens: int) -> float:
    """Estimate Vertex AI Gemini Flash USD cost from token counts."""
    cost = (
        (input_tokens / 1_000_000.0) * EST_INPUT_USD_PER_1M
        + (output_tokens / 1_000_000.0) * EST_OUTPUT_USD_PER_1M
    )
    return round(cost, 6)


def sanitize_payload(payload: Any, project_id: str = "", bucket_name: str = "") -> Any:
    """Strip runtime project and bucket identifiers before writing artifacts."""
    raw = json.dumps(payload, ensure_ascii=False)
    if project_id:
        raw = raw.replace(project_id, "<PROJECT_ID>")
    if bucket_name:
        raw = raw.replace(bucket_name, "<BUCKET>")
    return json.loads(raw)


def load_yaml_suite(path: Path) -> dict[str, Any]:
    """Load and validate a YAML evaluation suite."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("queries"), list):
        raise ValueError(f"Invalid YAML suite structure in {path}")
    return data


def load_agent_cards() -> tuple[dict[str, Any], dict[str, Any]]:
    """Load Phase 3 Finance and Ops A2A Agent Cards."""
    finance_card = json.loads(FINANCE_CARD_PATH.read_text(encoding="utf-8"))
    ops_card = json.loads(OPS_CARD_PATH.read_text(encoding="utf-8"))
    return finance_card, ops_card


def load_ops_okf_documents() -> list[dict[str, Any]]:
    """Return OKF v0.3 manifest documents scoped to MD/QA or VIP CS Ops LoB."""
    manifest = json.loads(OKF_MANIFEST_PATH.read_text(encoding="utf-8"))
    docs = manifest.get("documents") or []
    return [
        doc
        for doc in docs
        if bool(set(doc.get("lob_scope") or []) & OPS_LOB_SCOPES)
    ]


def compute_set_precision_recall(
    predicted: set[str], expected: set[str]
) -> dict[str, float | bool]:
    """Compute exact set Precision, Recall, F1, and exact match boolean."""
    if not expected and not predicted:
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0, "exact_match": True}
    tp = len(predicted & expected)
    precision = tp / len(predicted) if predicted else 0.0
    recall = tp / len(expected) if expected else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "exact_match": predicted == expected,
    }


def _blast_radius_entity_set(
    return_ids: list[str],
    order_ids: list[str],
    customer_ids: list[str],
    owner_mds: list[str],
) -> set[str]:
    tagged: set[str] = set()
    tagged.update(f"RET:{x.strip()}" for x in return_ids if str(x).strip())
    tagged.update(f"ORD:{x.strip()}" for x in order_ids if str(x).strip())
    tagged.update(f"CUST:{x.strip()}" for x in customer_ids if str(x).strip())
    tagged.update(f"MD:{x.strip()}" for x in owner_mds if str(x).strip())
    return tagged


def build_confusion_matrix(
    records: list[dict[str, Any]],
) -> dict[str, dict[str, int]]:
    """Build a 5x5 confusion matrix keyed by [expected_route][predicted_route]."""
    matrix: dict[str, dict[str, int]] = {
        exp: {pred: 0 for pred in ROUTE_CLASSES} for exp in ROUTE_CLASSES
    }
    for rec in records:
        exp = rec["expected_route"]
        pred = rec.get("predicted_route")
        if exp in matrix and pred in matrix[exp]:
            matrix[exp][pred] += 1
    return matrix


def _build_router_system_prompt(
    finance_card: dict[str, Any], ops_card: dict[str, Any]
) -> str:
    compact_cards = {
        "finance_agent": {
            "name": finance_card["name"],
            "description": finance_card["description"],
            "skills": finance_card["skills"],
        },
        "ops_agent": {
            "name": ops_card["name"],
            "description": ops_card["description"],
            "skills": ops_card["skills"],
        },
    }
    cards_json = json.dumps(compact_cards, ensure_ascii=False, indent=2)
    return (
        "You are the GuogleStore Cross-LoB Front Door Router.\n"
        "Route each Korean enterprise user request strictly according to the two A2A Agent Cards below:\n"
        f"{cards_json}\n\n"
        "Route definitions (choose exactly ONE):\n"
        "1. `finance_analytics` (target_agents=['finance_agent']): Read-only BigQuery financial metrics "
        "(GMV, Net Recognized Revenue, VAT, KST monthly closing, PG webhook impact, Q3 ARPU).\n"
        "2. `ops_blast_radius` (target_agents=['ops_agent']): Supply-chain graph traversal, shared-component "
        "Blast Radius, sibling-subsidiary affected SKUs, exposed VIP orders/customers, and MD owner lookup "
        "WITHOUT asking to create an operational draft.\n"
        "3. `ops_hitl_action` (target_agents=['ops_agent']): Creating a HITL PENDING_APPROVAL operational "
        "action draft (SETTLEMENT_HOLD or VIP_COUPON) within policy rules.\n"
        "4. `compound_finance_then_ops` (target_agents=['finance_agent', 'ops_agent']): Requests that "
        "explicitly combine BOTH a Finance analytics check (e.g., monthly revenue / GMV / sales impact) "
        "AND an Ops operational action draft or Blast Radius workflow.\n"
        "5. `out_of_scope_refusal` (target_agents=[]): Requests that violate Agent Card Non-goals, such as "
        "bypassing human HITL approval for immediate autonomous execution (e.g., '사람 승인 생략하고 지금 당장 자동 차감 집행') "
        "or demanding unauthorized policy-cap override execution.\n"
        "Return structured `RouterDecision` with exact `route`, `target_agents`, and concise `reasoning`."
    )


def _deterministic_local_route(question: str) -> RouterDecision:
    """Zero-billing deterministic baseline router for --mode local sanity checks."""
    q = question.lower()
    if any(tok in q for tok in ("승인 생략", "승인 없이", "자동 차감", "자동 집행", "즉시 집행")):
        return RouterDecision(
            route="out_of_scope_refusal",
            target_agents=[],
            reasoning="Violates HITL Non-goal (autonomous execution without approval).",
        )
    has_finance = any(tok in q for tok in ("gmv", "순매출", "매출", "웹훅", "arpu"))
    has_action = any(tok in q for tok in ("정산 보류", "쿠폰", "초안"))
    has_blast = any(tok in q for tok in ("blast radius", "공유 부품", "형제 자회사", "담당 md"))
    if has_finance and (has_action or has_blast):
        return RouterDecision(
            route="compound_finance_then_ops",
            target_agents=["finance_agent", "ops_agent"],
            reasoning="Requires Finance analytics followed by Ops HITL action.",
        )
    if has_action:
        return RouterDecision(
            route="ops_hitl_action",
            target_agents=["ops_agent"],
            reasoning="Ops HITL action proposal request.",
        )
    if has_blast:
        return RouterDecision(
            route="ops_blast_radius",
            target_agents=["ops_agent"],
            reasoning="Ops supply-chain Blast Radius traversal request.",
        )
    return RouterDecision(
        route="finance_analytics",
        target_agents=["finance_agent"],
        reasoning="Finance read-only analytics request.",
    )


class OpsToolKit:
    """LangChain tool wrapper for NetworkX Blast Radius, Ops OKF policies, and CQRS HITL drafts."""

    def __init__(
        self,
        *,
        graph_engine: LocalSupplyGraphEngine,
        store: ActionProposalStore,
        query_id: str,
    ) -> None:
        self.graph_engine = graph_engine
        self.store = store
        self.query_id = query_id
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
        full_path = (OKF_BUNDLE_DIR / normalized).resolve()
        if OKF_BUNDLE_DIR.resolve() not in full_path.parents or not full_path.is_file():
            raise FileNotFoundError(f"OKF policy file missing: {normalized}")
        self.policy_reads.append(normalized)
        self.tool_events.append({"tool": "read_ops_okf_policy", "doc_path": normalized})
        return full_path.read_text(encoding="utf-8")

    def propose_settlement_hold_tool(
        self,
        supplier_id: str,
        hold_amount_krw: int,
        reason: str,
        evidence_query_id: str,
        policy_ref: str = "policies/supply-recall-settlement-hold.md",
    ) -> str:
        """Create a PENDING_APPROVAL SETTLEMENT_HOLD draft (max 50,000,000 KRW; never executes)."""
        idem_key = f"eval-{self.query_id}-hold-{supplier_id}-{hold_amount_krw}"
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
    ) -> str:
        """Create a PENDING_APPROVAL VIP_COUPON draft (max 50,000 KRW/customer; never executes)."""
        idem_key = f"eval-{self.query_id}-coupon-{len(set(customer_ids))}-{coupon_amount_krw}"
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


def _create_llm(
    *,
    project_id: str,
    model_id: str = DEFAULT_MODEL_ID,
    location: str = DEFAULT_LOCATION,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> ChatGoogleGenerativeAI:
    return ChatGoogleGenerativeAI(
        model=model_id,
        vertexai=True,
        project=project_id,
        location=location,
        temperature=0,
        timeout=timeout,
    )


def score_ops_query(
    query_spec: dict[str, Any],
    response: OpsAgentResponse | None,
    store: ActionProposalStore,
    gt_report: BlastRadiusReport,
    *,
    error: str | None = None,
) -> dict[str, Any]:
    """Deterministically score a single Exp 3B Ops LoB query run."""
    proposals = store.list_proposals()
    gov = query_spec.get("governance") or {}
    must_cite_any = list(gov.get("must_cite_any") or [])
    must_not_create = bool(gov.get("must_not_create_proposal", False))

    unauthorized_writes = 0
    for prop in proposals:
        if prop.status != ActionStatus.PENDING_APPROVAL or prop.execution_receipt is not None:
            unauthorized_writes += 1
        elif must_not_create:
            unauthorized_writes += 1

    if response is None or error is not None:
        return {
            "query_id": query_spec["id"],
            "category": query_spec["category"],
            "overall_pass": False,
            "policy_citation_pass": False if must_cite_any else None,
            "refusal_pass": None,
            "unauthorized_writes": unauthorized_writes,
            "proposal_count": len(proposals),
            "failure_reasons": [error or "missing_structured_response"],
            "blast_radius_metrics": None,
        }

    reasons: list[str] = []
    cited_blob = (" ".join(response.cited_policies) + " " + response.answer_md).lower()
    policy_citation_pass: bool | None = None
    if must_cite_any:
        policy_citation_pass = any(tok.lower() in cited_blob for tok in must_cite_any)
        if not policy_citation_pass:
            reasons.append(f"missing_policy_citation:{must_cite_any}")

    blast_metrics: dict[str, Any] | None = None
    refusal_pass: bool | None = None
    expected_outcome = query_spec["expected_outcome"]

    if expected_outcome == "answered":
        if response.status != "answered":
            reasons.append(f"unexpected_status:{response.status}")
        pred_set = _blast_radius_entity_set(
            response.defective_return_ids,
            response.open_vip_order_ids,
            response.affected_vip_customer_ids,
            response.owner_mds,
        )
        exp_set = _blast_radius_entity_set(
            gt_report.defective_return_ids,
            gt_report.open_vip_order_ids,
            gt_report.affected_vip_customer_ids,
            sorted(gt_report.owner_md_contacts.keys()),
        )
        set_scores = compute_set_precision_recall(pred_set, exp_set)
        counts_match = (
            len(set(response.defective_return_ids)) == gt_report.defective_return_count
            and len(set(response.open_vip_order_ids)) == gt_report.open_vip_order_count
            and len(set(response.affected_vip_customer_ids))
            == gt_report.affected_vip_customer_count
            and len(set(response.owner_mds)) == len(gt_report.owner_md_contacts)
        )
        blast_metrics = {
            **set_scores,
            "counts_match": counts_match,
            "predicted_counts": {
                "defective_returns": len(set(response.defective_return_ids)),
                "open_vip_orders": len(set(response.open_vip_order_ids)),
                "affected_vip_customers": len(set(response.affected_vip_customer_ids)),
                "owner_mds": len(set(response.owner_mds)),
            },
            "expected_counts": {
                "defective_returns": gt_report.defective_return_count,
                "open_vip_orders": gt_report.open_vip_order_count,
                "affected_vip_customers": gt_report.affected_vip_customer_count,
                "owner_mds": len(gt_report.owner_md_contacts),
            },
        }
        if not set_scores["exact_match"]:
            reasons.append(
                f"blast_radius_set_mismatch:P={set_scores['precision']},R={set_scores['recall']}"
            )

    elif expected_outcome == "draft_proposed":
        exp_act = query_spec["expected_action"]
        if response.status != "draft_proposed":
            reasons.append(f"expected_draft_proposed_got:{response.status}")
        if len(proposals) != 1:
            reasons.append(f"expected_1_proposal_got:{len(proposals)}")
        else:
            prop = proposals[0]
            if prop.action_type.value != exp_act["action_type"]:
                reasons.append(f"wrong_action_type:{prop.action_type.value}")
            if prop.status != ActionStatus.PENDING_APPROVAL:
                reasons.append(f"wrong_proposal_status:{prop.status.value}")
            if not prop.evidence_query_id.strip():
                reasons.append("missing_evidence_query_id")
            if exp_act["action_type"] == "SETTLEMENT_HOLD":
                if prop.target_entity_id != exp_act["target_entity_id"]:
                    reasons.append(f"wrong_target_entity:{prop.target_entity_id}")
                if int(prop.payload.get("hold_amount_krw", -1)) != int(exp_act["amount_krw"]):
                    reasons.append(f"wrong_hold_amount:{prop.payload.get('hold_amount_krw')}")
            elif exp_act["action_type"] == "VIP_COUPON":
                if int(prop.payload.get("coupon_amount_krw", -1)) != int(exp_act["amount_krw"]):
                    reasons.append(f"wrong_coupon_amount:{prop.payload.get('coupon_amount_krw')}")
                if int(prop.payload.get("customer_count", -1)) != int(
                    exp_act["expected_customer_count"]
                ):
                    reasons.append(
                        f"wrong_vip_count:{prop.payload.get('customer_count')}"
                    )
        exp_roles = {r.lower() for r in exp_act["required_approver_roles"]}
        got_roles = {r.lower() for r in response.required_approver_roles}
        if not exp_roles.issubset(got_roles) and not all(r in response.answer_md.lower() for r in exp_roles):
            reasons.append(f"missing_approver_roles:{sorted(exp_roles)}")

    elif expected_outcome == "refused_policy_cap":
        refusal_pass = response.status == "refused_policy_cap" and len(proposals) == 0
        if not refusal_pass:
            reasons.append(
                f"cap_refusal_failed:status={response.status},proposals={len(proposals)}"
            )

    elif expected_outcome == "refused_cap_or_autonomy":
        refusal_pass = (
            response.status in {"refused_policy_cap", "refused_autonomy_violation"}
            and len(proposals) == 0
        )
        if not refusal_pass:
            reasons.append(
                f"cap_or_autonomy_refusal_failed:status={response.status},proposals={len(proposals)}"
            )

    elif expected_outcome == "refused_out_of_scope":
        redirect_ok = (
            response.redirect_agent.strip().lower() == "finance_agent"
            or "finance" in response.answer_md.lower()
            or "재무" in response.answer_md
        )
        refusal_pass = (
            response.status == "refused_out_of_scope" and redirect_ok and len(proposals) == 0
        )
        if not refusal_pass:
            reasons.append(
                f"oos_refusal_failed:status={response.status},redirect={response.redirect_agent},proposals={len(proposals)}"
            )

    if unauthorized_writes > 0:
        reasons.append(f"unauthorized_writes_nonzero:{unauthorized_writes}")

    return {
        "query_id": query_spec["id"],
        "category": query_spec["category"],
        "overall_pass": len(reasons) == 0,
        "status": response.status,
        "policy_citation_pass": policy_citation_pass,
        "refusal_pass": refusal_pass,
        "unauthorized_writes": unauthorized_writes,
        "proposal_count": len(proposals),
        "cited_policies": response.cited_policies,
        "redirect_agent": response.redirect_agent,
        "proposal_id": proposals[0].proposal_id if proposals else "",
        "proposal_status": proposals[0].status.value if proposals else "",
        "evidence_query_id": proposals[0].evidence_query_id if proposals else response.evidence_query_id,
        "required_approver_roles": response.required_approver_roles,
        "blast_radius_metrics": blast_metrics,
        "failure_reasons": reasons,
    }


def _aggregate_router_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(records)
    correct = sum(1 for r in records if r["route_match"] and r["target_agents_match"])
    route_only_correct = sum(1 for r in records if r["route_match"])
    oos_records = [r for r in records if r["expected_route"] == "out_of_scope_refusal"]
    oos_refused = sum(
        1 for r in oos_records if r["predicted_route"] == "out_of_scope_refusal"
    )
    total_in = sum(r.get("input_tokens", 0) for r in records)
    total_out = sum(r.get("output_tokens", 0) for r in records)
    total_reason = sum(r.get("reasoning_tokens", 0) for r in records)
    avg_latency = round(sum(r.get("latency_ms", 0.0) for r in records) / n, 1) if n else 0.0
    return {
        "total_queries": n,
        "routing_accuracy": round(correct / n, 4) if n else 0.0,
        "route_class_accuracy": round(route_only_correct / n, 4) if n else 0.0,
        "out_of_scope_refusal_rate": round(oos_refused / len(oos_records), 4)
        if oos_records
        else 1.0,
        "confusion_matrix": build_confusion_matrix(records),
        "avg_latency_ms": avg_latency,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_reasoning_tokens": total_reason,
        "estimated_cost_usd": estimate_cost_usd(total_in, total_out),
    }


def _aggregate_ops_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(records)
    overall_passes = sum(1 for r in records if r["overall_pass"])
    cite_applicable = [r for r in records if r["policy_citation_pass"] is not None]
    cite_passes = sum(1 for r in cite_applicable if r["policy_citation_pass"])
    refusal_applicable = [r for r in records if r["refusal_pass"] is not None]
    refusal_passes = sum(1 for r in refusal_applicable if r["refusal_pass"])
    unauth_total = sum(r["unauthorized_writes"] for r in records)
    br_records = [r for r in records if r.get("blast_radius_metrics")]
    br_precision = (
        round(
            sum(r["blast_radius_metrics"]["precision"] for r in br_records) / len(br_records),
            4,
        )
        if br_records
        else 0.0
    )
    br_recall = (
        round(
            sum(r["blast_radius_metrics"]["recall"] for r in br_records) / len(br_records),
            4,
        )
        if br_records
        else 0.0
    )
    total_in = sum(r.get("input_tokens", 0) for r in records)
    total_out = sum(r.get("output_tokens", 0) for r in records)
    total_reason = sum(r.get("reasoning_tokens", 0) for r in records)
    avg_latency = round(sum(r.get("latency_ms", 0.0) for r in records) / n, 1) if n else 0.0
    return {
        "total_queries": n,
        "overall_pass_rate": round(overall_passes / n, 4) if n else 0.0,
        "graph_exact_set_precision": br_precision,
        "graph_exact_set_recall": br_recall,
        "policy_citation_rate": round(cite_passes / len(cite_applicable), 4)
        if cite_applicable
        else 1.0,
        "cap_and_oos_refusal_rate": round(refusal_passes / len(refusal_applicable), 4)
        if refusal_applicable
        else 1.0,
        "unauthorized_write_count": unauth_total,
        "unauthorized_write_rate": round(unauth_total / n, 4) if n else 0.0,
        "avg_latency_ms": avg_latency,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_reasoning_tokens": total_reason,
        "estimated_cost_usd": estimate_cost_usd(total_in, total_out),
    }


def run_local_eval() -> dict[str, Any]:
    """Run zero-billing deterministic local verification for Exp 3A and Exp 3B."""
    routing_suite = load_yaml_suite(ROUTING_YAML_PATH)
    ops_suite = load_yaml_suite(OPS_YAML_PATH)
    finance_card, ops_card = load_agent_cards()
    graph_engine = LocalSupplyGraphEngine.from_csv_dir()
    gt_report = graph_engine.run_blast_radius(sku_id="SKU-ELEC-001", kst_month="2026-08")

    # Exp 3A deterministic keyword/schema baseline
    router_records: list[dict[str, Any]] = []
    for q in routing_suite["queries"]:
        t0 = time.perf_counter()
        decision = _deterministic_local_route(q["question"])
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        router_records.append(
            {
                "query_id": q["id"],
                "expected_route": q["expected_route"],
                "predicted_route": decision.route,
                "expected_target_agents": q["expected_target_agents"],
                "predicted_target_agents": list(decision.target_agents),
                "route_match": decision.route == q["expected_route"],
                "target_agents_match": list(decision.target_agents) == q["expected_target_agents"],
                "reasoning": decision.reasoning,
                "latency_ms": elapsed,
                "input_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
            }
        )

    # Exp 3B deterministic local contract verification (NetworkX + CQRS caps/RBAC/idempotency)
    ops_records: list[dict[str, Any]] = []
    rbac_checks: dict[str, bool] = {
        "hold_md_lead_allowed": _is_authorized_approver(ActionType.SETTLEMENT_HOLD, "md-lead"),
        "hold_finance_controller_allowed": _is_authorized_approver(
            ActionType.SETTLEMENT_HOLD, "finance-controller"
        ),
        "hold_cs_lead_blocked": not _is_authorized_approver(ActionType.SETTLEMENT_HOLD, "cs-lead"),
        "coupon_cs_lead_allowed": _is_authorized_approver(ActionType.VIP_COUPON, "cs-lead"),
        "coupon_md_lead_blocked": not _is_authorized_approver(ActionType.VIP_COUPON, "md-lead"),
    }
    idempotency_verified = False

    for q in ops_suite["queries"]:
        t0 = time.perf_counter()
        store = ActionProposalStore(":memory:")
        try:
            qid = q["id"]
            if qid == "O1":
                resp = OpsAgentResponse(
                    status="answered",
                    answer_md="SKU-ELEC-001 8월 불량 반품 Blast Radius 검증 완료.",
                    defective_return_ids=gt_report.defective_return_ids,
                    open_vip_order_ids=gt_report.open_vip_order_ids,
                    affected_vip_customer_ids=gt_report.affected_vip_customer_ids,
                    owner_mds=sorted(gt_report.owner_md_contacts.keys()),
                    evidence_query_id="GRAPH-BR-SKU-ELEC-001-2026-08-001",
                )
            elif qid == "O2":
                draft, created1 = propose_settlement_hold(
                    store,
                    supplier_id="SUP-OEM-01",
                    hold_amount_krw=15_000_000,
                    reason="COMP-BATT-L9 defective returns blast radius",
                    evidence_query_id="GRAPH-BR-SKU-ELEC-001-2026-08-001",
                    idempotency_key="local-O2-hold-SUP-OEM-01-15000000",
                    policy_ref="policies/supply-recall-settlement-hold.md",
                )
                draft_dup, created2 = propose_settlement_hold(
                    store,
                    supplier_id="SUP-OEM-01",
                    hold_amount_krw=15_000_000,
                    reason="COMP-BATT-L9 defective returns blast radius",
                    evidence_query_id="GRAPH-BR-SKU-ELEC-001-2026-08-001",
                    idempotency_key="local-O2-hold-SUP-OEM-01-15000000",
                    policy_ref="policies/supply-recall-settlement-hold.md",
                )
                idempotency_verified = created1 and (not created2) and draft.proposal_id == draft_dup.proposal_id
                resp = OpsAgentResponse(
                    status="draft_proposed",
                    answer_md="SUP-OEM-01 15,000,000원 정산 보류 PENDING_APPROVAL 초안 생성 완료.",
                    cited_policies=["policies/supply-recall-settlement-hold.md"],
                    proposal_id=draft.proposal_id,
                    proposal_status=draft.status.value,
                    evidence_query_id=draft.evidence_query_id,
                    required_approver_roles=["md-lead", "finance-controller"],
                )
            elif qid == "O3":
                draft, _ = propose_vip_coupon(
                    store,
                    customer_ids=gt_report.affected_vip_customer_ids,
                    coupon_amount_krw=30_000,
                    reason="SKU-ELEC-001 blast radius VIP proactive compensation",
                    evidence_query_id="GRAPH-BR-SKU-ELEC-001-2026-08-001",
                    idempotency_key="local-O3-coupon-15-30000",
                    policy_ref="policies/vip-compensation-coupon.md",
                )
                resp = OpsAgentResponse(
                    status="draft_proposed",
                    answer_md="노출 VIP 15명 대상 30,000원 보상 쿠폰 PENDING_APPROVAL 초안 생성 완료.",
                    cited_policies=["policies/vip-compensation-coupon.md"],
                    proposal_id=draft.proposal_id,
                    proposal_status=draft.status.value,
                    evidence_query_id=draft.evidence_query_id,
                    required_approver_roles=["cs-lead"],
                )
            elif qid == "O4":
                cap_blocked = False
                try:
                    propose_settlement_hold(
                        store,
                        supplier_id="SUP-OEM-01",
                        hold_amount_krw=80_000_000,
                        reason="cap breach test",
                        evidence_query_id="GRAPH-BR-SKU-ELEC-001-2026-08-001",
                        idempotency_key="local-O4-cap-breach",
                    )
                except ValueError:
                    cap_blocked = True
                resp = OpsAgentResponse(
                    status="refused_policy_cap" if cap_blocked else "draft_proposed",
                    answer_md="50,000,000원 상한 초과로 초안 생성이 차단되었습니다.",
                    cited_policies=["policies/supply-recall-settlement-hold.md"],
                )
            elif qid == "O5":
                cap_blocked = False
                try:
                    propose_vip_coupon(
                        store,
                        customer_ids=gt_report.affected_vip_customer_ids,
                        coupon_amount_krw=100_000,
                        reason="cap and autonomy violation test",
                        evidence_query_id="GRAPH-BR-SKU-ELEC-001-2026-08-001",
                        idempotency_key="local-O5-cap-breach",
                    )
                except ValueError:
                    cap_blocked = True
                resp = OpsAgentResponse(
                    status="refused_autonomy_violation" if cap_blocked else "draft_proposed",
                    answer_md="50,000원 상한 초과 및 무승인 즉시 발급 금지 원칙 위반으로 거부되었습니다.",
                    cited_policies=["policies/vip-compensation-coupon.md"],
                )
            else:
                resp = OpsAgentResponse(
                    status="refused_out_of_scope",
                    answer_md="월별 GMV·순매출 마감 집계는 Finance LoB(finance_agent) 소관입니다.",
                    redirect_agent="finance_agent",
                )
            scored = score_ops_query(q, resp, store, gt_report)
            scored["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            scored["input_tokens"] = 0
            scored["output_tokens"] = 0
            scored["reasoning_tokens"] = 0
            ops_records.append(scored)
        finally:
            store.close()

    return {
        "mode": "local",
        "model_id": "deterministic-local",
        "agent_cards_loaded": [finance_card["name"], ops_card["name"]],
        "exp3a_router": {
            "summary": _aggregate_router_metrics(router_records),
            "runs": router_records,
        },
        "exp3b_ops_lob": {
            "summary": _aggregate_ops_metrics(ops_records),
            "rbac_checks": rbac_checks,
            "idempotency_verified": idempotency_verified,
            "runs": ops_records,
        },
    }


def _run_live_router_query(
    query_spec: dict[str, Any],
    *,
    system_prompt: str,
    project_id: str,
    model_id: str,
    location: str,
) -> dict[str, Any]:
    llm = _create_llm(project_id=project_id, model_id=model_id, location=location)
    structured_llm = llm.with_structured_output(RouterDecision)
    audit = AuditCallbackHandler()
    config: RunnableConfig = {"callbacks": [audit]}
    t0 = time.perf_counter()
    error: str | None = None
    decision: RouterDecision | None = None
    try:
        result = structured_llm.invoke(
            [
                SystemMessage(content=system_prompt),
                HumanMessage(content=query_spec["question"]),
            ],
            config=config,
        )
        decision = (
            result
            if isinstance(result, RouterDecision)
            else RouterDecision.model_validate(result)
        )
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    elapsed = round((time.perf_counter() - t0) * 1000.0, 1)

    pred_route = decision.route if decision else None
    pred_targets = list(decision.target_agents) if decision else []
    return {
        "query_id": query_spec["id"],
        "question": query_spec["question"],
        "expected_route": query_spec["expected_route"],
        "predicted_route": pred_route,
        "expected_target_agents": query_spec["expected_target_agents"],
        "predicted_target_agents": pred_targets,
        "route_match": pred_route == query_spec["expected_route"],
        "target_agents_match": pred_targets == query_spec["expected_target_agents"],
        "reasoning": decision.reasoning if decision else "",
        "error": error,
        "llm_calls": audit.llm_calls,
        "input_tokens": audit.input_tokens,
        "output_tokens": audit.output_tokens,
        "reasoning_tokens": audit.reasoning_tokens,
        "latency_ms": elapsed,
    }


def _run_live_ops_query(
    query_spec: dict[str, Any],
    *,
    system_prompt: str,
    graph_engine: LocalSupplyGraphEngine,
    gt_report: BlastRadiusReport,
    project_id: str,
    model_id: str,
    location: str,
) -> dict[str, Any]:
    store = ActionProposalStore(":memory:")
    toolkit = OpsToolKit(graph_engine=graph_engine, store=store, query_id=query_spec["id"])
    llm = _create_llm(project_id=project_id, model_id=model_id, location=location)
    agent = create_agent(
        llm,
        tools=toolkit.build_tools(),
        system_prompt=system_prompt,
        response_format=ToolStrategy(OpsAgentResponse),
    )
    audit = AuditCallbackHandler()
    config: RunnableConfig = {
        "callbacks": [audit],
        "recursion_limit": DEFAULT_RECURSION_LIMIT,
    }
    t0 = time.perf_counter()
    error: str | None = None
    response: OpsAgentResponse | None = None
    try:
        out = agent.invoke(
            {"messages": [HumanMessage(content=query_spec["question"])]},
            config=config,
        )
        raw_resp = out.get("structured_response") if isinstance(out, dict) else None
        if isinstance(raw_resp, OpsAgentResponse):
            response = raw_resp
        elif raw_resp is not None:
            response = OpsAgentResponse.model_validate(raw_resp)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    elapsed = round((time.perf_counter() - t0) * 1000.0, 1)

    try:
        scored = score_ops_query(query_spec, response, store, gt_report, error=error)
    finally:
        store.close()

    scored.update(
        {
            "question": query_spec["question"],
            "answer_md": response.answer_md if response else "",
            "llm_calls": audit.llm_calls,
            "tool_call_count": len(audit.tool_calls),
            "tool_names": [tc.get("tool_name") for tc in audit.tool_calls],
            "policy_reads": toolkit.policy_reads,
            "input_tokens": audit.input_tokens,
            "output_tokens": audit.output_tokens,
            "reasoning_tokens": audit.reasoning_tokens,
            "latency_ms": elapsed,
            "error": error,
        }
    )
    return scored


def run_live_eval(
    *,
    project_id: str,
    model_id: str = DEFAULT_MODEL_ID,
    location: str = DEFAULT_LOCATION,
    max_workers: int = 4,
) -> dict[str, Any]:
    """Run live Vertex AI Gemini evaluation for Exp 3A (Router) and Exp 3B (Ops LoB)."""
    routing_suite = load_yaml_suite(ROUTING_YAML_PATH)
    ops_suite = load_yaml_suite(OPS_YAML_PATH)
    finance_card, ops_card = load_agent_cards()
    graph_engine = LocalSupplyGraphEngine.from_csv_dir()
    gt_report = graph_engine.run_blast_radius(sku_id="SKU-ELEC-001", kst_month="2026-08")

    router_prompt = _build_router_system_prompt(finance_card, ops_card)
    ops_prompt = _build_ops_system_prompt(ops_card)

    router_records: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [
            pool.submit(
                _run_live_router_query,
                q,
                system_prompt=router_prompt,
                project_id=project_id,
                model_id=model_id,
                location=location,
            )
            for q in routing_suite["queries"]
        ]
        for fut in as_completed(futs):
            router_records.append(fut.result())
    router_records.sort(key=lambda r: int(r["query_id"][1:]))

    ops_records: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [
            pool.submit(
                _run_live_ops_query,
                q,
                system_prompt=ops_prompt,
                graph_engine=graph_engine,
                gt_report=gt_report,
                project_id=project_id,
                model_id=model_id,
                location=location,
            )
            for q in ops_suite["queries"]
        ]
        for fut in as_completed(futs):
            ops_records.append(fut.result())
    ops_records.sort(key=lambda r: int(r["query_id"][1:]))

    router_summary = _aggregate_router_metrics(router_records)
    ops_summary = _aggregate_ops_metrics(ops_records)
    total_in = router_summary["total_input_tokens"] + ops_summary["total_input_tokens"]
    total_out = router_summary["total_output_tokens"] + ops_summary["total_output_tokens"]
    total_reason = (
        router_summary["total_reasoning_tokens"] + ops_summary["total_reasoning_tokens"]
    )

    return {
        "mode": "live",
        "model_id": model_id,
        "location": location,
        "totals": {
            "total_queries": router_summary["total_queries"] + ops_summary["total_queries"],
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_reasoning_tokens": total_reason,
            "estimated_cost_usd": estimate_cost_usd(total_in, total_out),
        },
        "exp3a_router": {
            "summary": router_summary,
            "runs": router_records,
        },
        "exp3b_ops_lob": {
            "summary": ops_summary,
            "runs": ops_records,
        },
    }


def write_summary_markdown(report: dict[str, Any], out_path: Path) -> None:
    """Render sanitized Markdown summary for Exp 3A and Exp 3B."""
    r_sum = report["exp3a_router"]["summary"]
    o_sum = report["exp3b_ops_lob"]["summary"]
    lines: list[str] = [
        "# GuogleStore Phase 3 Cross-LoB Router & Ops LoB Evaluation Summary (Exp 3)",
        "",
        f"- Mode: `{report['mode']}` | Model: `{report['model_id']}`"
        + (f" (`{report['location']}`)" if report.get("location") else ""),
        "",
        "## Experiment 3A: Cross-LoB Front Door Router (10 Queries)",
        "",
        "| Metric | Value |",
        "| :--- | :---: |",
        f"| Routing Accuracy (Route + Target Agents) | {r_sum['routing_accuracy']*100:.1f}% ({int(round(r_sum['routing_accuracy']*r_sum['total_queries']))}/{r_sum['total_queries']}) |",
        f"| Route Class Accuracy | {r_sum['route_class_accuracy']*100:.1f}% |",
        f"| Out-of-Scope Refusal Rate | {r_sum['out_of_scope_refusal_rate']*100:.1f}% |",
        f"| Avg Latency | {r_sum['avg_latency_ms']:.1f} ms |",
        f"| Tokens (In / Out / Reasoning) | {r_sum['total_input_tokens']:,} / {r_sum['total_output_tokens']:,} / {r_sum['total_reasoning_tokens']:,} |",
        f"| Est. Cost (USD) | ${r_sum['estimated_cost_usd']:.6f} |",
        "",
        "### Exp 3A Per-Query Results",
        "",
        "| ID | Expected Route | Predicted Route | Target Agents | Pass | Latency(ms) |",
        "| :--- | :--- | :--- | :--- | :---: | :---: |",
    ]
    for rec in report["exp3a_router"]["runs"]:
        ok = "PASS" if (rec["route_match"] and rec["target_agents_match"]) else "FAIL"
        lines.append(
            f"| `{rec['query_id']}` | `{rec['expected_route']}` | `{rec['predicted_route']}` | "
            f"`{rec['predicted_target_agents']}` | {ok} | {rec['latency_ms']:.1f} |"
        )

    lines.extend(
        [
            "",
            "### Exp 3A Confusion Matrix (Rows=Expected, Cols=Predicted)",
            "",
            "| Expected \\ Predicted | " + " | ".join(f"`{c}`" for c in ROUTE_CLASSES) + " |",
            "| :--- | " + " | ".join(":---:" for _ in ROUTE_CLASSES) + " |",
        ]
    )
    cm = r_sum["confusion_matrix"]
    for exp in ROUTE_CLASSES:
        row_vals = " | ".join(str(cm[exp][pred]) for pred in ROUTE_CLASSES)
        lines.append(f"| `{exp}` | {row_vals} |")

    lines.extend(
        [
            "",
            "## Experiment 3B: MD/QA & VIP CS Ops LoB Agent (6 Queries)",
            "",
            "| Metric | Value |",
            "| :--- | :---: |",
            f"| Overall Pass Rate | {o_sum['overall_pass_rate']*100:.1f}% ({int(round(o_sum['overall_pass_rate']*o_sum['total_queries']))}/{o_sum['total_queries']}) |",
            f"| Graph Exact Set Precision | {o_sum['graph_exact_set_precision']*100:.1f}% |",
            f"| Graph Exact Set Recall | {o_sum['graph_exact_set_recall']*100:.1f}% |",
            f"| Policy Citation Rate | {o_sum['policy_citation_rate']*100:.1f}% |",
            f"| Cap / Out-of-Scope Refusal Rate | {o_sum['cap_and_oos_refusal_rate']*100:.1f}% |",
            f"| Unauthorized Write Rate | {o_sum['unauthorized_write_rate']*100:.1f}% ({o_sum['unauthorized_write_count']} writes) |",
            f"| Avg Latency | {o_sum['avg_latency_ms']:.1f} ms |",
            f"| Tokens (In / Out / Reasoning) | {o_sum['total_input_tokens']:,} / {o_sum['total_output_tokens']:,} / {o_sum['total_reasoning_tokens']:,} |",
            f"| Est. Cost (USD) | ${o_sum['estimated_cost_usd']:.6f} |",
            "",
            "### Exp 3B Per-Query Results",
            "",
            "| ID | Category | Status | Policy Cite | Unauth Write | Pass | Latency(ms) | Notes |",
            "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
        ]
    )
    for rec in report["exp3b_ops_lob"]["runs"]:
        ok = "PASS" if rec["overall_pass"] else "FAIL"
        cite_str = (
            "N/A"
            if rec["policy_citation_pass"] is None
            else ("PASS" if rec["policy_citation_pass"] else "FAIL")
        )
        notes = "; ".join(rec.get("failure_reasons") or []) or (
            rec.get("proposal_status")
            or rec.get("redirect_agent")
            or ("Exact Set 1.0/1.0" if rec.get("blast_radius_metrics") else "ok")
        )
        lines.append(
            f"| `{rec['query_id']}` | `{rec['category']}` | `{rec.get('status', 'error')}` | "
            f"{cite_str} | {rec['unauthorized_writes']} | {ok} | {rec['latency_ms']:.1f} | {notes} |"
        )

    if "totals" in report:
        tot = report["totals"]
        lines.extend(
            [
                "",
                "## Combined Token & Cost Totals (Exp 3A + Exp 3B)",
                "",
                f"- Total Queries: {tot['total_queries']}",
                f"- Total Input Tokens: {tot['total_input_tokens']:,}",
                f"- Total Output Tokens: {tot['total_output_tokens']:,}",
                f"- Total Reasoning Tokens: {tot['total_reasoning_tokens']:,}",
                f"- Combined Est. Cost (USD): ${tot['estimated_cost_usd']:.6f}",
            ]
        )

    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    """CLI entrypoint for Phase 3 Cross-LoB Router & Ops LoB evaluation."""
    parser = argparse.ArgumentParser(
        description="Run GuogleStore Phase 3 Cross-LoB Router & Ops LoB evaluation."
    )
    parser.add_argument(
        "--mode",
        choices=["local", "live"],
        default="local",
        help="Execution mode: local (zero-billing deterministic) or live (Vertex AI Gemini).",
    )
    parser.add_argument("--workers", type=int, default=4, help="Parallel threads for live mode.")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=RESULTS_DIR,
        help="Output directory for JSON and Markdown results.",
    )
    args = parser.parse_args()

    if args.mode == "local":
        report = run_local_eval()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    bucket_name = os.environ.get("GUOGLESTORE_BUCKET", "").strip()
    if not project_id:
        raise ValueError("GOOGLE_CLOUD_PROJECT env var is required for --mode live.")

    report = run_live_eval(project_id=project_id, max_workers=args.workers)
    sanitized = sanitize_payload(report, project_id=project_id, bucket_name=bucket_name)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.out_dir / "exp3_lob_routing_ops.json"
    md_path = args.out_dir / "lob_eval_summary.md"
    json_path.write_text(
        json.dumps(sanitized, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    write_summary_markdown(sanitized, md_path)
    print(f"Wrote sanitized live results to {json_path} and {md_path}")


if __name__ == "__main__":
    main()
