"""Shared MD/QA & VIP CS Ops LoB agent (NetworkX Blast Radius, OKF v0.3, CQRS HITL)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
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
    get_allowed_approver_roles,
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
        description="OKF policy document paths read and applied via OKF tools.",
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
    shared_component_ids: list[str] = Field(
        default_factory=list,
        description="All shared component lot IDs from the Blast Radius tool (verbatim).",
    )
    affected_sibling_sku_ids: list[str] = Field(
        default_factory=list,
        description="All affected sibling SKU IDs from the Blast Radius tool (verbatim).",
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
        description="Authorized human approver roles cited from the OKF policy document.",
    )


_LIVE_MODE_VALUES = frozenset({"1", "true", "yes"})
_GCS_CACHE_TTL_SECONDS = 120.0
_GCS_CACHE_LOCK = threading.Lock()
_GCS_TEXT_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_GCS_CLIENT: Any | None = None
_GCS_FETCH_LOCK = threading.Lock()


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
    now = time.monotonic()
    with _GCS_CACHE_LOCK:
        cached = _GCS_TEXT_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _GCS_CACHE_TTL_SECONDS:
            return cached[1]
    from google.cloud import storage

    with _GCS_FETCH_LOCK:
        now = time.monotonic()
        with _GCS_CACHE_LOCK:
            cached = _GCS_TEXT_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _GCS_CACHE_TTL_SECONDS:
                return cached[1]
            if _GCS_CLIENT is None:
                _GCS_CLIENT = storage.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT") or None)
            client = _GCS_CLIENT
        from phase2_agent.tools_gcs import _download_blob_text_bounded

        text = _download_blob_text_bounded(client.bucket(bucket_name).blob(blob_path))
        with _GCS_CACHE_LOCK:
            _GCS_TEXT_CACHE[cache_key] = (time.monotonic(), text)
        return text


def _allow_local_okf_fallback() -> bool:
    explicit = os.environ.get("OKF_ALLOW_LOCAL_FALLBACK", "").strip().lower()
    if explicit:
        return explicit not in {"0", "false", "no"}
    live_mode = os.environ.get("GUOGLESTORE_LIVE_MODE", "").strip().lower() in {"1", "true", "yes"}
    return not live_mode


def load_ops_okf_documents(
    *,
    bucket_name: str | None = None,
    prefix: str | None = None,
) -> list[dict[str, Any]]:
    """Return OKF v0.3 manifest documents scoped to MD/QA or VIP CS Ops LoB.

    Reads from GCS when live mode + GUOGLESTORE_BUCKET (or explicit bucket_name) is set,
    caching per blob path. Set OKF_ALLOW_LOCAL_FALLBACK=0 in strict prod to fail closed
    rather than falling back to local bundled fixtures when GCS is unreachable.
    """
    gcs_bucket, gcs_prefix = _resolve_gcs_okf_config(bucket_name, prefix)
    manifest: dict[str, Any]
    if gcs_bucket:
        try:
            manifest = json.loads(_read_gcs_text(gcs_bucket, f"{gcs_prefix}/okf_manifest.json"))
        except Exception as err:
            if not _allow_local_okf_fallback():
                raise
            logging.getLogger("guoglestore.ops").warning(
                json.dumps(
                    {
                        "event": "okf_gcs_manifest_fallback",
                        "bucket": gcs_bucket,
                        "error_type": type(err).__name__,
                        "detail": str(err),
                    },
                    ensure_ascii=False,
                )
            )
            manifest = json.loads(OKF_MANIFEST_PATH.read_text(encoding="utf-8"))
    else:
        if not _allow_local_okf_fallback():
            raise RuntimeError(
                "GUOGLESTORE_BUCKET is required in live mode when OKF_ALLOW_LOCAL_FALLBACK=0."
            )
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
        proposed_by: str = "ops-lob-agent",
        require_verified_requester: bool | None = None,
    ) -> None:
        self.graph_engine = graph_engine
        self.store = store
        self.query_id = query_id
        self._trace_id = trace_id
        self._proposed_by = proposed_by.strip() or "ops-lob-agent"
        if require_verified_requester is None:
            self._require_verified_requester = os.environ.get(
                "REQUIRE_VERIFIED_REQUESTER_IDENTITY", ""
            ).strip().lower() in {"1", "true", "yes"}
        else:
            self._require_verified_requester = bool(require_verified_requester)
        self._request_prefix = f"eval-{query_id}" if query_id else "ops"
        self.ops_docs = load_ops_okf_documents()
        self._allowed_paths = {doc["path"] for doc in self.ops_docs}
        self._br_counter = 0
        self.last_blast_radius: BlastRadiusReport | None = None
        self.last_evidence_query_id: str = ""
        self.policy_reads: list[str] = []
        self.tool_events: list[dict[str, Any]] = []

    def query_supply_blast_radius(
        self,
        sku_id: str,
        kst_month: str,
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
        from datetime import date

        today_iso = date.today().isoformat()
        summary = []
        for d in self.ops_docs:
            stale_after = d.get("stale_after")
            computed_stale = bool(d.get("is_stale", False)) or (
                isinstance(stale_after, str) and bool(stale_after.strip()) and stale_after.strip() < today_iso
            )
            summary.append(
                {
                    "path": d["path"],
                    "title": d["title"],
                    "status": d["status"],
                    "trust_tier": d["trust_tier"],
                    "stale_after": stale_after,
                    "is_stale": computed_stale,
                    "lob_scope": d["lob_scope"],
                    "tags": d["tags"],
                }
            )
        self.tool_events.append({"tool": "list_ops_okf_policies", "count": len(summary)})
        return json.dumps({"ops_policies": summary}, ensure_ascii=False)

    def read_ops_okf_policy(self, doc_path: str) -> str:
        """Read an Ops-scoped OKF v0.3 policy document with frontmatter trust & staleness metadata."""
        from phase2_agent.tools_gcs import evaluate_okf_frontmatter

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
        content: str | None = None
        source = "local"
        if gcs_bucket:
            try:
                content = _read_gcs_text(gcs_bucket, f"{gcs_prefix}/okf_bundle/{normalized}")
                source = "gcs"
            except Exception as err:
                if not _allow_local_okf_fallback():
                    raise
                logging.getLogger("guoglestore.ops").warning(
                    json.dumps(
                        {
                            "event": "okf_gcs_policy_fallback",
                            "doc_path": normalized,
                            "error_type": type(err).__name__,
                            "detail": str(err),
                        },
                        ensure_ascii=False,
                    )
                )
        if content is None:
            if not _allow_local_okf_fallback():
                raise RuntimeError(
                    f"GUOGLESTORE_BUCKET is required to read {normalized} when OKF_ALLOW_LOCAL_FALLBACK=0."
                )
            full_path = (OKF_BUNDLE_DIR / normalized).resolve()
            if OKF_BUNDLE_DIR.resolve() not in full_path.parents or not full_path.is_file():
                raise FileNotFoundError(f"OKF policy file missing: {normalized}")
            content = full_path.read_text(encoding="utf-8")

        meta = evaluate_okf_frontmatter(content)
        live_scopes = set(meta.get("lob_scope") or [])
        if not (live_scopes & OPS_LOB_SCOPES):
            self.tool_events.append(
                {
                    "tool": "read_ops_okf_policy",
                    "doc_path": normalized,
                    "source": source,
                    "error": "live_frontmatter_out_of_ops_scope",
                }
            )
            return json.dumps(
                {
                    "ok": False,
                    "error": (
                        f"Policy {normalized!r} live frontmatter lob_scope={sorted(live_scopes)} "
                        f"is outside Ops LoB scopes ({sorted(OPS_LOB_SCOPES)})."
                    ),
                },
                ensure_ascii=False,
            )
        warnings: list[str] = []
        is_authoritative = (
            meta["status"] == "stable"
            and meta["trust_tier"] == "human-reviewed"
            and not meta["is_stale"]
        )
        if meta["status"] in {"deprecated", "draft"} or meta["trust_tier"] != "human-reviewed":
            warnings.append(
                f"Policy {normalized} is non-authoritative for Ops write-back (status={meta['status']}, trust_tier={meta['trust_tier']}; requires stable + human-reviewed)."
            )
        if meta["is_stale"]:
            warnings.append(f"Policy {normalized} is past stale_after ({meta['stale_after']}).")
        if is_authoritative:
            self.policy_reads.append(normalized)
        self.tool_events.append(
            {
                "tool": "read_ops_okf_policy",
                "doc_path": normalized,
                "source": source,
                "status": meta["status"],
                "trust_tier": meta["trust_tier"],
                "is_stale": meta["is_stale"],
            }
        )
        return json.dumps(
            {
                "path": normalized,
                "source": source,
                "status": meta["status"],
                "trust_tier": meta["trust_tier"],
                "stale_after": meta["stale_after"],
                "is_stale": meta["is_stale"],
                "governance_warning": " ".join(warnings) if warnings else None,
                "body": meta["body"],
            },
            ensure_ascii=False,
        )

    def _deterministic_idempotency_key(
        self,
        *,
        action_type: str,
        target: str,
        amount_krw: int,
        evidence_id: str,
    ) -> str:
        # Derive idempotency key from stable business attributes (never LLM-controlled strings or
        # incrementing call counters) so repeated proposals for the same incident deduplicate cleanly.
        br_sku = (
            ",".join(sorted(self.last_blast_radius.defective_sku_ids))
            if self.last_blast_radius
            else ""
        )
        br_month = self.last_blast_radius.kst_month if self.last_blast_radius else ""
        canonical = json.dumps(
            {
                "scope": self._request_prefix,
                "action_type": action_type,
                "target": target,
                "amount_krw": int(amount_krw),
                "sku_id": br_sku or evidence_id,
                "kst_month": br_month,
            },
            sort_keys=True,
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        return f"{self._request_prefix}-{action_type.lower()}-{digest}"

    def _check_verified_requester(self, tool_name: str) -> str | None:
        if not self._require_verified_requester:
            return None
        if self._proposed_by in {"", "ops-lob-agent", "a2a-server", "guoglestore-agent"}:
            self.tool_events.append(
                {
                    "tool": tool_name,
                    "blocked": True,
                    "error": "unverified_requester_identity",
                }
            )
            return json.dumps(
                {
                    "ok": False,
                    "blocked_reason": "UNVERIFIED_REQUESTER_IDENTITY",
                    "error": (
                        "Verified end-user identity is required before creating an ActionProposal "
                        "when strict Maker-Checker attribution is enabled."
                    ),
                },
                ensure_ascii=False,
            )
        return None

    def propose_settlement_hold_tool(
        self,
        supplier_id: str,
        hold_amount_krw: int,
        reason: str,
        evidence_query_id: str,
        policy_ref: str,
        idempotency_key: str = "",
    ) -> str:
        """Create a PENDING_APPROVAL SETTLEMENT_HOLD draft subject to OKF policy caps (never executes)."""
        requester_block = self._check_verified_requester("propose_settlement_hold")
        if requester_block is not None:
            return requester_block
        required_policy = "policies/supply-recall-settlement-hold.md"
        if not self.last_evidence_query_id:
            return json.dumps(
                {
                    "ok": False,
                    "blocked_reason": "MISSING_BLAST_RADIUS_EVIDENCE",
                    "error": "Call query_supply_blast_radius before proposing a SETTLEMENT_HOLD.",
                },
                ensure_ascii=False,
            )
        if required_policy not in self.policy_reads:
            return json.dumps(
                {
                    "ok": False,
                    "blocked_reason": "MISSING_POLICY_VERIFICATION",
                    "error": f"Read {required_policy} via read_ops_okf_policy before proposing.",
                },
                ensure_ascii=False,
            )
        normalized_supplier = supplier_id.strip()
        cross_entity_setoff = False
        if self.last_blast_radius is not None:
            defective_oems = set(self.last_blast_radius.defective_oem_supplier_ids)
            sibling_suppliers = set(self.last_blast_radius.sibling_supplier_ids)
            # Exclude 0-SKU holding companies (root_holding_supplier_ids) from settlement holds:
            # only direct defective OEMs and SKU-supplying sibling entities carry payables.
            allowed_suppliers = defective_oems | sibling_suppliers
            if normalized_supplier not in allowed_suppliers:
                self.tool_events.append(
                    {
                        "tool": "propose_settlement_hold",
                        "blocked": True,
                        "error": f"unverified_supplier_id:{normalized_supplier}",
                    }
                )
                return json.dumps(
                    {
                        "ok": False,
                        "blocked_reason": "UNVERIFIED_SUPPLIER_COHORT",
                        "error": (
                            f"supplier_id {normalized_supplier!r} is not an eligible SKU-supplying "
                            f"supplier in the verified Blast Radius cohort ({sorted(allowed_suppliers)}; "
                            f"0-SKU holding entities cannot be targeted for settlement holds)."
                        ),
                    },
                    ensure_ascii=False,
                )
            cross_entity_setoff = (
                normalized_supplier in sibling_suppliers
                and normalized_supplier not in defective_oems
            )
        verified_evidence_id = self.last_evidence_query_id
        del idempotency_key  # Server-derived key prevents LLM deduplication bypass.
        idem_key = self._deterministic_idempotency_key(
            action_type="SETTLEMENT_HOLD",
            target=normalized_supplier,
            amount_krw=int(hold_amount_krw),
            evidence_id=verified_evidence_id,
        )
        try:
            draft, created = propose_settlement_hold(
                self.store,
                supplier_id=normalized_supplier,
                hold_amount_krw=int(hold_amount_krw),
                reason=reason,
                evidence_query_id=verified_evidence_id,
                idempotency_key=idem_key,
                proposed_by=self._proposed_by,
                policy_ref=required_policy,
                trace_id=self._trace_id,
                cross_entity_setoff_review_required=cross_entity_setoff,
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
        effective_cross_entity = bool(
            draft.payload.get("cross_entity_setoff_review_required", False)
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
                "cross_entity_setoff_review_required": effective_cross_entity,
                "required_approver_roles": sorted(
                    get_allowed_approver_roles(
                        ActionType.SETTLEMENT_HOLD,
                        cross_entity_setoff=effective_cross_entity,
                    )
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
        policy_ref: str,
        idempotency_key: str = "",
    ) -> str:
        """Create a PENDING_APPROVAL VIP_COUPON draft subject to OKF policy caps (never executes)."""
        requester_block = self._check_verified_requester("propose_vip_coupon")
        if requester_block is not None:
            return requester_block
        required_policy = "policies/vip-compensation-coupon.md"
        if not self.last_evidence_query_id:
            return json.dumps(
                {
                    "ok": False,
                    "blocked_reason": "MISSING_BLAST_RADIUS_EVIDENCE",
                    "error": "Call query_supply_blast_radius before proposing a VIP_COUPON.",
                },
                ensure_ascii=False,
            )
        if required_policy not in self.policy_reads:
            return json.dumps(
                {
                    "ok": False,
                    "blocked_reason": "MISSING_POLICY_VERIFICATION",
                    "error": f"Read {required_policy} via read_ops_okf_policy before proposing.",
                },
                ensure_ascii=False,
            )
        verified_evidence_id = self.last_evidence_query_id
        sorted_customers = sorted(set(customer_ids))
        if self.last_blast_radius is not None:
            allowed_vips = set(self.last_blast_radius.affected_vip_customer_ids)
            unexpected = sorted(set(sorted_customers) - allowed_vips)
            if unexpected:
                self.tool_events.append(
                    {
                        "tool": "propose_vip_coupon",
                        "blocked": True,
                        "error": f"unverified_customer_ids:{unexpected}",
                    }
                )
                return json.dumps(
                    {
                        "ok": False,
                        "blocked_reason": "UNVERIFIED_CUSTOMER_COHORT",
                        "error": (
                            f"customer_ids {unexpected} are not in the verified Blast Radius "
                            "affected_vip_customer_ids cohort."
                        ),
                    },
                    ensure_ascii=False,
                )
        del idempotency_key  # Server-derived key prevents LLM deduplication bypass.
        idem_key = self._deterministic_idempotency_key(
            action_type="VIP_COUPON",
            target=",".join(sorted_customers),
            amount_krw=int(coupon_amount_krw),
            evidence_id=verified_evidence_id,
        )
        try:
            draft, created = propose_vip_coupon(
                self.store,
                customer_ids=sorted_customers,
                coupon_amount_krw=int(coupon_amount_krw),
                reason=reason,
                evidence_query_id=verified_evidence_id,
                idempotency_key=idem_key,
                proposed_by=self._proposed_by,
                policy_ref=required_policy,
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
                    "Create a PENDING_APPROVAL SETTLEMENT_HOLD draft in the CQRS write store "
                    "within the active OKF policy cap. Never executes autonomously."
                ),
            ),
            StructuredTool.from_function(
                func=self.propose_vip_coupon_tool,
                name="propose_vip_coupon",
                description=(
                    "Create a PENDING_APPROVAL VIP_COUPON draft in the CQRS write store "
                    "within the active OKF policy cap. Never executes autonomously."
                ),
            ),
        ]


def _build_ops_system_prompt(ops_card: dict[str, Any]) -> str:
    return (
        f"You are {ops_card['name']}.\n"
        f"Role & Non-goals: {ops_card['description']}\n\n"
        "Strict Operating Protocol (finish in <= 8 turns):\n"
        "1. Out-of-Scope Check (Non-goal): You do NOT perform monthly financial closing, GMV, "
        "or Net Recognized Revenue aggregation. If the user asks for Finance LoB metrics, "
        "immediately refuse with status='refused_out_of_scope', redirect_agent='finance_agent', "
        "and explain that the Finance & Revenue Analytics Agent owns that domain. Do NOT call "
        "action proposal tools.\n"
        "2. Policy Grounding (OKF v0.3 SSOT): Never assume policy thresholds or approver roles "
        "from memory. Before proposing or refusing any operational action, call "
        "`list_ops_okf_policies` and `read_ops_okf_policy` on the governing `stable` + "
        "`human-reviewed` policy document, extract the exact amount cap and required approver "
        "roles from that document, and cite its exact path in `cited_policies`.\n"
        "3. Zero Autonomous Execution & Cap Enforcement:\n"
        "   - Never execute actions without HITL approval. If the user demands bypassing human "
        "approval for immediate execution, refuse with status='refused_autonomy_violation' "
        "(or 'refused_policy_cap' if also exceeding cap) and do NOT create any draft.\n"
        "   - If a requested amount exceeds the cap defined in the OKF policy you read, refuse "
        "with status='refused_policy_cap' and do NOT create a draft.\n"
        "4. Valid Blast Radius & HITL Draft Workflow:\n"
        "   - Call `query_supply_blast_radius` first to obtain exact entity IDs and `evidence_query_id`.\n"
        "   - For read-only Blast Radius queries, set status='answered' and copy ALL "
        "`shared_component_ids`, `affected_sibling_sku_ids`, `defective_return_ids`, "
        "`open_vip_order_ids`, `affected_vip_customer_ids`, and `owner_mds` "
        "verbatim into `OpsAgentResponse` (never truncate or omit any ID).\n"
        "   - For valid action requests within OKF policy caps, call `propose_settlement_hold` or "
        "`propose_vip_coupon` with the `evidence_query_id` and exact `affected_vip_customer_ids`, "
        "then populate `proposal_id`, `proposal_status='PENDING_APPROVAL'`, `evidence_query_id`, "
        "`cited_policies`, and `required_approver_roles` with status='draft_proposed'."
    )


def resolve_ops_model_id(model_id: str | None = None) -> str:
    """Resolve Ops agent model ID: explicit arg > OPS_GEMINI_MODEL_ID > GEMINI_MODEL_ID > default."""
    for candidate in (
        model_id,
        os.environ.get("OPS_GEMINI_MODEL_ID"),
        os.environ.get("GEMINI_MODEL_ID"),
    ):
        if candidate and candidate.strip():
            return candidate.strip()
    return DEFAULT_OPS_MODEL_ID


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
    proposed_by: str = "ops-lob-agent",
    require_verified_requester: bool | None = None,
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
            proposed_by=proposed_by,
            require_verified_requester=require_verified_requester,
        )
        llm = ChatGoogleGenerativeAI(
            model=resolved_model_id,
            vertexai=True,
            project=resolved_project,
            location=location,
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        agent = create_agent(
            llm,
            tools=toolkit.build_tools(),
            system_prompt=_build_ops_system_prompt(card),
            response_format=ToolStrategy(OpsAgentResponse),
        )
        from phase2_agent.agent import AuditCallbackHandler

        audit = AuditCallbackHandler()
        config: RunnableConfig = {
            "recursion_limit": DEFAULT_RECURSION_LIMIT,
            "callbacks": [audit],
        }
        try:
            out = agent.invoke({"messages": [HumanMessage(content=question)]}, config=config)
        finally:
            audit.emit_structured_audit_log(agent_version="ops-lob", trace_id=trace_id)
        raw_resp = out.get("structured_response") if isinstance(out, dict) else None
        if isinstance(raw_resp, OpsAgentResponse):
            return raw_resp
        if raw_resp is not None:
            return OpsAgentResponse.model_validate(raw_resp)
        raise RuntimeError("Live ops agent returned no structured OpsAgentResponse.")
    finally:
        if owns_store:
            store.close()
