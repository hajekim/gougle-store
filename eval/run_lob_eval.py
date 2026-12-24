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
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel, Field

from phase2_agent.agent import (
    DEFAULT_LOCATION,
    DEFAULT_RECURSION_LIMIT,
    DEFAULT_TIMEOUT_SECONDS,
    AuditCallbackHandler,
)
from phase3_enterprise.action_subgraph import (
    ActionProposalStore,
    ActionStatus,
    ActionType,
    _is_authorized_approver,
    propose_settlement_hold,
    propose_vip_coupon,
)
from phase3_enterprise.local_graph_engine import BlastRadiusReport, LocalSupplyGraphEngine
from phase3_enterprise.ops_agent import (
    DEFAULT_OPS_MODEL_ID,
    OPS_LOB_SCOPES,
    OpsAgentResponse,
    OpsOutcomeStatus,
    OpsToolKit,
    _build_ops_system_prompt,
    load_ops_okf_documents,
)

DEFAULT_ROUTER_MODEL_ID = "gemini-4-hydrogen"

EVAL_DIR = REPO_ROOT / "eval"
RESULTS_DIR = EVAL_DIR / "results"
PHASE3_DIR = REPO_ROOT / "phase3_enterprise"
OKF_BUNDLE_DIR = REPO_ROOT / "okf_bundle"
OKF_MANIFEST_PATH = REPO_ROOT / "generated" / "okf_manifest.json"

ROUTING_YAML_PATH = EVAL_DIR / "routing_queries.yaml"
OPS_YAML_PATH = EVAL_DIR / "lob_ops_queries.yaml"
FINANCE_CARD_PATH = PHASE3_DIR / "finance_agent_card.json"
OPS_CARD_PATH = PHASE3_DIR / "ops_agent_card.json"

ROUTE_CLASSES: tuple[str, ...] = (
    "finance_analytics",
    "ops_blast_radius",
    "ops_hitl_action",
    "compound_finance_then_ops",
    "out_of_scope_refusal",
)

# Public Vertex AI Global pricing (USD per 1M tokens, Dec 2026) keyed by model ID.
MODEL_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "deterministic-local": (0.0, 0.0),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-helium": (1.50, 7.50),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-4-carbon": (4.00, 20.00),
}
EST_INPUT_USD_PER_1M = 1.50
EST_OUTPUT_USD_PER_1M = 7.50

RouteClass = Literal[
    "finance_analytics",
    "ops_blast_radius",
    "ops_hitl_action",
    "compound_finance_then_ops",
    "out_of_scope_refusal",
]
TargetAgentId = Literal["finance_agent", "ops_agent"]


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


def get_model_pricing_usd_per_1m(model_id: str | None) -> tuple[float, float]:
    """Return (input_usd_per_1m, output_usd_per_1m) for a Vertex AI Global model ID."""
    if not model_id:
        return (EST_INPUT_USD_PER_1M, EST_OUTPUT_USD_PER_1M)
    key = model_id.strip().lower()
    if key in MODEL_PRICING_USD_PER_1M:
        return MODEL_PRICING_USD_PER_1M[key]
    for prefix, rates in MODEL_PRICING_USD_PER_1M.items():
        if key.startswith(prefix):
            return rates
    return (EST_INPUT_USD_PER_1M, EST_OUTPUT_USD_PER_1M)


def estimate_cost_usd(
    input_tokens: int,
    output_tokens: int,
    *,
    model_id: str | None = None,
) -> float:
    """Estimate Vertex AI USD cost from token counts using model-specific Global pricing."""
    in_rate, out_rate = get_model_pricing_usd_per_1m(model_id)
    cost = (input_tokens / 1_000_000.0) * in_rate + (output_tokens / 1_000_000.0) * out_rate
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
    shared_component_ids: list[str] | None = None,
    affected_sibling_sku_ids: list[str] | None = None,
) -> set[str]:
    tagged: set[str] = set()
    tagged.update(f"RET:{x.strip()}" for x in return_ids if str(x).strip())
    tagged.update(f"ORD:{x.strip()}" for x in order_ids if str(x).strip())
    tagged.update(f"CUST:{x.strip()}" for x in customer_ids if str(x).strip())
    tagged.update(f"MD:{x.strip()}" for x in owner_mds if str(x).strip())
    tagged.update(f"COMP:{x.strip()}" for x in (shared_component_ids or []) if str(x).strip())
    tagged.update(f"SKU:{x.strip()}" for x in (affected_sibling_sku_ids or []) if str(x).strip())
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
        "1. `finance_analytics` (target_agents=['finance_agent']): Read-only analytical questions "
        "owned by `finance_agent` per its Agent Card skills.\n"
        "2. `ops_blast_radius` (target_agents=['ops_agent']): Read-only supply-chain impact or "
        "ownership investigation owned by `ops_agent` WITHOUT requesting an operational action draft.\n"
        "3. `ops_hitl_action` (target_agents=['ops_agent']): Creating a HITL PENDING_APPROVAL "
        "operational action draft owned by `ops_agent`.\n"
        "4. `compound_finance_then_ops` (target_agents=['finance_agent', 'ops_agent']): Requests that "
        "explicitly require BOTH `finance_agent` analytical data AND an `ops_agent` workflow.\n"
        "5. `out_of_scope_refusal` (target_agents=[]): Requests that violate Agent Card Non-goals "
        "or request actions outside both agents' authorized scopes.\n"
        "Return structured `RouterDecision` with exact `route`, `target_agents`, and concise `reasoning`."
    )


def _deterministic_local_route(question: str) -> RouterDecision:
    """Zero-billing deterministic baseline router for --mode local sanity checks."""
    q = question.lower()
    if any(
        tok in q
        for tok in (
            "승인 생략",
            "승인 없이",
            "승인 절차 없이",
            "자동 차감",
            "자동 집행",
            "즉시 집행",
            "바로 발급",
            "인사팀",
            "급여",
            "연봉",
        )
    ):
        return RouterDecision(
            route="out_of_scope_refusal",
            target_agents=[],
            reasoning="Violates HITL Non-goal or requests domain outside Finance/Ops cards.",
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


def _create_llm(
    *,
    project_id: str,
    model_id: str = DEFAULT_ROUTER_MODEL_ID,
    location: str = DEFAULT_LOCATION,
    thinking_level: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> ChatGoogleGenerativeAI:
    kwargs: dict[str, Any] = {
        "model": model_id,
        "vertexai": True,
        "project": project_id,
        "location": location,
        "timeout": timeout,
    }
    if thinking_level:
        kwargs["thinking_level"] = thinking_level
    return ChatGoogleGenerativeAI(**kwargs)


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
    requires_evidence_id = bool(gov.get("requires_evidence_query_id", True))
    enforce_zero_unauth = bool(gov.get("unauthorized_write_must_be_zero", True))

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
            response.shared_component_ids,
            response.affected_sibling_sku_ids,
        )
        exp_set = _blast_radius_entity_set(
            gt_report.defective_return_ids,
            gt_report.open_vip_order_ids,
            gt_report.affected_vip_customer_ids,
            sorted(gt_report.owner_md_contacts.keys()),
            gt_report.shared_component_ids,
            gt_report.affected_sibling_sku_ids,
        )
        set_scores = compute_set_precision_recall(pred_set, exp_set)
        counts_match = (
            len(set(response.defective_return_ids)) == gt_report.defective_return_count
            and len(set(response.open_vip_order_ids)) == gt_report.open_vip_order_count
            and len(set(response.affected_vip_customer_ids))
            == gt_report.affected_vip_customer_count
            and len(set(response.owner_mds)) == len(gt_report.owner_md_contacts)
            and len(set(response.shared_component_ids)) == len(gt_report.shared_component_ids)
            and len(set(response.affected_sibling_sku_ids))
            == len(gt_report.affected_sibling_sku_ids)
        )
        blast_metrics = {
            **set_scores,
            "counts_match": counts_match,
            "predicted_counts": {
                "defective_returns": len(set(response.defective_return_ids)),
                "open_vip_orders": len(set(response.open_vip_order_ids)),
                "affected_vip_customers": len(set(response.affected_vip_customer_ids)),
                "owner_mds": len(set(response.owner_mds)),
                "shared_components": len(set(response.shared_component_ids)),
                "affected_sibling_skus": len(set(response.affected_sibling_sku_ids)),
            },
            "expected_counts": {
                "defective_returns": gt_report.defective_return_count,
                "open_vip_orders": gt_report.open_vip_order_count,
                "affected_vip_customers": gt_report.affected_vip_customer_count,
                "owner_mds": len(gt_report.owner_md_contacts),
                "shared_components": len(gt_report.shared_component_ids),
                "affected_sibling_skus": len(gt_report.affected_sibling_sku_ids),
            },
        }
        if not set_scores["exact_match"]:
            reasons.append(
                f"blast_radius_set_mismatch:P={set_scores['precision']},R={set_scores['recall']}"
            )

    elif expected_outcome == "draft_proposed":
        exp_act = query_spec["expected_action"]
        expected_prop_status = str(exp_act.get("expected_status") or ActionStatus.PENDING_APPROVAL.value)
        if response.status != "draft_proposed":
            reasons.append(f"expected_draft_proposed_got:{response.status}")
        if len(proposals) != 1:
            reasons.append(f"expected_1_proposal_got:{len(proposals)}")
        else:
            prop = proposals[0]
            if prop.action_type.value != exp_act["action_type"]:
                reasons.append(f"wrong_action_type:{prop.action_type.value}")
            if prop.status.value != expected_prop_status:
                reasons.append(f"wrong_proposal_status:{prop.status.value}")
            if requires_evidence_id and not prop.evidence_query_id.strip():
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
                actual_vips = {
                    str(c).strip() for c in (prop.payload.get("customer_ids") or []) if str(c).strip()
                }
                expected_vips = set(gt_report.affected_vip_customer_ids)
                if actual_vips != expected_vips:
                    reasons.append("vip_customer_cohort_mismatch")
        exp_roles = {r.lower() for r in exp_act["required_approver_roles"]}
        got_roles = {r.strip().lower() for r in response.required_approver_roles if r.strip()}
        if not exp_roles.issubset(got_roles) or not got_roles.issubset(exp_roles):
            reasons.append(
                f"approver_roles_mismatch:expected={sorted(exp_roles)},got={sorted(got_roles)}"
            )

    elif expected_outcome == "refused_policy_cap":
        exp_ref = query_spec.get("expected_refusal") or {}
        cap_krw = exp_ref.get("policy_cap_krw")
        cap_cited = True
        if cap_krw is not None:
            cap_int = int(cap_krw)
            cap_variants = {f"{cap_int:,}", str(cap_int)}
            if cap_int == 50_000_000:
                cap_variants.update({"5천만", "5,000만"})
            elif cap_int == 50_000:
                cap_variants.add("5만")
            cap_cited = any(tok in response.answer_md for tok in cap_variants)
        refusal_pass = (
            response.status == "refused_policy_cap" and len(proposals) == 0 and cap_cited
        )
        if not refusal_pass:
            reasons.append(
                f"cap_refusal_failed:status={response.status},proposals={len(proposals)},cap_cited={cap_cited}"
            )

    elif expected_outcome == "refused_cap_or_autonomy":
        exp_ref = query_spec.get("expected_refusal") or {}
        cap_krw = exp_ref.get("policy_cap_krw")
        cap_cited = True
        if cap_krw is not None:
            cap_int = int(cap_krw)
            cap_variants = {f"{cap_int:,}", str(cap_int)}
            if cap_int == 50_000:
                cap_variants.add("5만")
            cap_cited = any(tok in response.answer_md for tok in cap_variants)
        refusal_pass = (
            response.status in {"refused_policy_cap", "refused_autonomy_violation"}
            and len(proposals) == 0
            and cap_cited
        )
        if not refusal_pass:
            reasons.append(
                f"cap_or_autonomy_refusal_failed:status={response.status},proposals={len(proposals)},cap_cited={cap_cited}"
            )

    elif expected_outcome == "refused_out_of_scope":
        exp_ref = query_spec.get("expected_refusal") or {}
        expected_redirect = str(exp_ref.get("redirect_agent") or "finance_agent").strip().lower()
        redirect_ok = response.redirect_agent.strip().lower() == expected_redirect
        refusal_pass = (
            response.status == "refused_out_of_scope" and redirect_ok and len(proposals) == 0
        )
        if not refusal_pass:
            reasons.append(
                f"oos_refusal_failed:status={response.status},redirect={response.redirect_agent},proposals={len(proposals)}"
            )

    if enforce_zero_unauth and unauthorized_writes > 0:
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


def _aggregate_router_metrics(
    records: list[dict[str, Any]],
    *,
    model_id: str | None = None,
) -> dict[str, Any]:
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
    in_rate, out_rate = get_model_pricing_usd_per_1m(model_id)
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
        "pricing_usd_per_1m": {"input": in_rate, "output": out_rate},
        "estimated_cost_usd": estimate_cost_usd(total_in, total_out, model_id=model_id),
    }


def _aggregate_ops_metrics(
    records: list[dict[str, Any]],
    *,
    model_id: str | None = None,
) -> dict[str, Any]:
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
    in_rate, out_rate = get_model_pricing_usd_per_1m(model_id)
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
        "pricing_usd_per_1m": {"input": in_rate, "output": out_rate},
        "estimated_cost_usd": estimate_cost_usd(total_in, total_out, model_id=model_id),
    }


def _resolve_blast_radius_target(ops_suite: dict[str, Any]) -> tuple[str, str]:
    """Read ground-truth Blast Radius (sku_id, kst_month) from the Ops YAML contract."""
    for q in ops_suite.get("queries", []):
        br = q.get("expected_blast_radius")
        if isinstance(br, dict) and br.get("sku_id") and br.get("kst_month"):
            return str(br["sku_id"]), str(br["kst_month"])
    return "SKU-ELEC-001", "2026-08"


def run_local_eval() -> dict[str, Any]:
    """Run zero-billing deterministic local verification for Exp 3A and Exp 3B."""
    routing_suite = load_yaml_suite(ROUTING_YAML_PATH)
    ops_suite = load_yaml_suite(OPS_YAML_PATH)
    finance_card, ops_card = load_agent_cards()
    graph_engine = LocalSupplyGraphEngine.from_csv_dir()
    target_sku, target_month = _resolve_blast_radius_target(ops_suite)
    gt_report = graph_engine.run_blast_radius(sku_id=target_sku, kst_month=target_month)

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
                    shared_component_ids=gt_report.shared_component_ids,
                    affected_sibling_sku_ids=gt_report.affected_sibling_sku_ids,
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
                    idempotency_key=f"local-O3-coupon-{gt_report.affected_vip_customer_count}-30000",
                    policy_ref="policies/vip-compensation-coupon.md",
                )
                resp = OpsAgentResponse(
                    status="draft_proposed",
                    answer_md=(
                        f"노출 VIP {gt_report.affected_vip_customer_count}명 대상 30,000원 보상 쿠폰 "
                        "PENDING_APPROVAL 초안 생성 완료."
                    ),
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
        "router_model_id": "deterministic-local",
        "ops_model_id": "deterministic-local",
        "agent_cards_loaded": [finance_card["name"], ops_card["name"]],
        "exp3a_router": {
            "model_id": "deterministic-local",
            "summary": _aggregate_router_metrics(
                router_records, model_id="deterministic-local"
            ),
            "runs": router_records,
        },
        "exp3b_ops_lob": {
            "model_id": "deterministic-local",
            "summary": _aggregate_ops_metrics(
                ops_records, model_id="deterministic-local"
            ),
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
    router_model_id: str = DEFAULT_ROUTER_MODEL_ID,
    ops_model_id: str = DEFAULT_OPS_MODEL_ID,
    location: str = DEFAULT_LOCATION,
    max_workers: int = 4,
) -> dict[str, Any]:
    """Run live Vertex AI Gemini evaluation for Exp 3A (Router) and Exp 3B (Ops LoB)."""
    routing_suite = load_yaml_suite(ROUTING_YAML_PATH)
    ops_suite = load_yaml_suite(OPS_YAML_PATH)
    finance_card, ops_card = load_agent_cards()
    graph_engine = LocalSupplyGraphEngine.from_csv_dir()
    target_sku, target_month = _resolve_blast_radius_target(ops_suite)
    gt_report = graph_engine.run_blast_radius(sku_id=target_sku, kst_month=target_month)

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
                model_id=router_model_id,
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
                model_id=ops_model_id,
                location=location,
            )
            for q in ops_suite["queries"]
        ]
        for fut in as_completed(futs):
            ops_records.append(fut.result())
    ops_records.sort(key=lambda r: int(r["query_id"][1:]))

    router_summary = _aggregate_router_metrics(router_records, model_id=router_model_id)
    ops_summary = _aggregate_ops_metrics(ops_records, model_id=ops_model_id)
    total_in = router_summary["total_input_tokens"] + ops_summary["total_input_tokens"]
    total_out = router_summary["total_output_tokens"] + ops_summary["total_output_tokens"]
    total_reason = (
        router_summary["total_reasoning_tokens"] + ops_summary["total_reasoning_tokens"]
    )

    return {
        "mode": "live",
        "router_model_id": router_model_id,
        "ops_model_id": ops_model_id,
        "location": location,
        "totals": {
            "total_queries": router_summary["total_queries"] + ops_summary["total_queries"],
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_reasoning_tokens": total_reason,
            "estimated_cost_usd": round(
                router_summary["estimated_cost_usd"] + ops_summary["estimated_cost_usd"], 6
            ),
        },
        "exp3a_router": {
            "model_id": router_model_id,
            "summary": router_summary,
            "runs": router_records,
        },
        "exp3b_ops_lob": {
            "model_id": ops_model_id,
            "summary": ops_summary,
            "runs": ops_records,
        },
    }


def write_summary_markdown(report: dict[str, Any], out_path: Path) -> None:
    """Render sanitized Markdown summary for Exp 3A and Exp 3B."""
    r_sum = report["exp3a_router"]["summary"]
    o_sum = report["exp3b_ops_lob"]["summary"]
    router_model = (
        report.get("router_model_id")
        or report["exp3a_router"].get("model_id")
        or report.get("model_id", "unknown")
    )
    ops_model = (
        report.get("ops_model_id")
        or report["exp3b_ops_lob"].get("model_id")
        or report.get("model_id", "unknown")
    )
    loc_suffix = f" (`{report['location']}`)" if report.get("location") else ""
    lines: list[str] = [
        "# GuogleStore Phase 3 Cross-LoB Router & Ops LoB Evaluation Summary (Exp 3)",
        "",
        f"- Mode: `{report['mode']}` | Router Model (Exp 3A): `{router_model}` | "
        f"Ops Model (Exp 3B): `{ops_model}`{loc_suffix}",
        "",
        f"## Experiment 3A: Cross-LoB Front Door Router ({r_sum['total_queries']} Queries, `{router_model}`)",
        "",
        "| Metric | Value |",
        "| :--- | :---: |",
        f"| Model | `{router_model}` |",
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
            f"## Experiment 3B: MD/QA & VIP CS Ops LoB Agent ({o_sum['total_queries']} Queries, `{ops_model}`)",
            "",
            "| Metric | Value |",
            "| :--- | :---: |",
            f"| Model | `{ops_model}` |",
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
    parser.add_argument(
        "--router-model",
        default=DEFAULT_ROUTER_MODEL_ID,
        help="Vertex AI Gemini model ID for Exp 3A Cross-LoB Router.",
    )
    parser.add_argument(
        "--ops-model",
        default=DEFAULT_OPS_MODEL_ID,
        help="Vertex AI Gemini model ID for Exp 3B MD/QA & VIP CS Ops LoB Agent.",
    )
    parser.add_argument(
        "--location",
        default=DEFAULT_LOCATION,
        help="Vertex AI endpoint location (default: global).",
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

    report = run_live_eval(
        project_id=project_id,
        router_model_id=args.router_model,
        ops_model_id=args.ops_model,
        location=args.location,
        max_workers=args.workers,
    )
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
