"""CQRS Write Plane and LangGraph HITL Action Subgraph (zero BigQuery mutations)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, TypedDict

import httpx

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel, Field


class ActionStatus(str, Enum):
    """Lifecycle states matching Spanner ActionProposals CHECK constraint."""

    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED_EXECUTED = "APPROVED_EXECUTED"
    REJECTED = "REJECTED"


class ActionType(str, Enum):
    """Supported closed-loop operational write-back actions."""

    SETTLEMENT_HOLD = "SETTLEMENT_HOLD"
    VIP_COUPON = "VIP_COUPON"


SETTLEMENT_HOLD_MAX_KRW = 50_000_000
VIP_COUPON_MAX_KRW = 50_000

APPROVER_ROLES_BY_ACTION: dict[ActionType, frozenset[str]] = {
    ActionType.SETTLEMENT_HOLD: frozenset({"md-lead", "finance-controller"}),
    ActionType.VIP_COUPON: frozenset({"cs-lead"}),
}


class ApproverAuthVerifier(Protocol):
    """Protocol for verifying human approver identity & RBAC authorization.

    In production, implement this with verified OIDC/IAP JWT claim extraction rather than
    trusting caller-supplied role strings.
    """

    def is_authorized(self, action_type: ActionType, approver: str) -> bool: ...


class PrefixApproverVerifier:
    """Reference verifier matching 'role:identity' prefixes for local/CI verification."""

    def is_authorized(self, action_type: ActionType, approver: str) -> bool:
        return _is_authorized_approver(action_type, approver)


class ExternalActionExecutor(Protocol):
    """Protocol for executing approved CQRS proposals against an ERP/OMS/coupon backend."""

    def execute(self, proposal: ActionDraft, *, approver: str) -> str: ...


class StubActionExecutor:
    """Zero-billing deterministic executor for local verification and CI."""

    def execute(self, proposal: ActionDraft, *, approver: str) -> str:
        return f"EXEC-{proposal.proposal_id}"


class HttpErpActionExecutor:
    """Production hybrid adapter dispatching approved proposals to an on-prem/cloud ERP API.

    Sends Idempotency-Key and X-Trace-Id headers over Direct VPC Egress / Private Endpoint.
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        bearer_token: str | None = None,
        timeout_seconds: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        resolved = (
            base_url if base_url is not None else os.environ.get("ONPREM_ERP_BASE_URL", "")
        ).strip()
        if not resolved:
            raise ValueError("ONPREM_ERP_BASE_URL or base_url is required for HttpErpActionExecutor.")
        self.base_url = resolved.rstrip("/")
        self.bearer_token = (
            bearer_token
            if bearer_token is not None
            else os.environ.get("ONPREM_ERP_BEARER_TOKEN", "")
        ).strip()
        self.timeout_seconds = timeout_seconds
        self._client = client

    def execute(self, proposal: ActionDraft, *, approver: str) -> str:
        endpoint = f"{self.base_url}/api/v1/actions/{proposal.action_type.value.lower()}"
        headers = {
            "Idempotency-Key": proposal.idempotency_key,
            "X-Trace-Id": proposal.trace_id or proposal.proposal_id,
            "Content-Type": "application/json",
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        body = {
            "proposal_id": proposal.proposal_id,
            "action_type": proposal.action_type.value,
            "target_entity_id": proposal.target_entity_id,
            "payload": proposal.payload,
            "evidence_query_id": proposal.evidence_query_id,
            "policy_ref": proposal.policy_ref,
            "approver": approver,
        }
        if self._client is not None:
            resp = self._client.post(endpoint, json=body, headers=headers, timeout=self.timeout_seconds)
        else:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(endpoint, json=body, headers=headers)
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        return str(data.get("receipt_id") or f"ERP-{proposal.proposal_id}")


def _is_authorized_approver(action_type: ActionType, approver: str) -> bool:
    allowed_roles = APPROVER_ROLES_BY_ACTION[action_type]
    normalized = approver.strip()
    if normalized in allowed_roles:
        return True
    prefix = normalized.split(":", 1)[0].strip()
    return prefix in allowed_roles


class ActionDraft(BaseModel):
    """Structured operational action proposal persisted in the CQRS write store."""

    proposal_id: str
    idempotency_key: str
    action_type: ActionType
    target_entity_id: str
    payload: dict[str, Any]
    evidence_query_id: str
    policy_ref: str = ""
    trace_id: str = ""
    status: ActionStatus = ActionStatus.PENDING_APPROVAL
    proposed_by: str = "guoglestore-agent"
    approver: str | None = None
    execution_receipt: str | None = None
    created_at: str
    decided_at: str | None = None
    executed_at: str | None = None


class ApprovalDecision(BaseModel):
    """Human approver payload supplied via LangGraph Command(resume=...)."""

    approved: bool
    approver: str = Field(min_length=1)
    comment: str = ""


class ActionGraphState(TypedDict, total=False):
    """LangGraph HITL state for proposing and executing an operational action."""

    action_type: str
    idempotency_key: str
    evidence_query_id: str
    policy_ref: str
    trace_id: str
    proposed_by: str
    params: dict[str, Any]
    proposal_id: str
    deduplicated: bool
    status: str
    approver: str | None
    execution_receipt: str | None
    decision_approved: bool | None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ActionProposalStore:
    """Transactional SQLite store mirroring Spanner ActionProposals for local runs."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS action_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    action_type TEXT NOT NULL,
                    target_entity_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    evidence_query_id TEXT NOT NULL,
                    policy_ref TEXT NOT NULL DEFAULT '',
                    trace_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL CHECK (
                        status IN ('PENDING_APPROVAL', 'APPROVED_EXECUTED', 'REJECTED')
                    ),
                    proposed_by TEXT NOT NULL,
                    approver TEXT,
                    execution_receipt TEXT,
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    executed_at TEXT
                )
                """
            )

    def _row_to_draft(self, row: sqlite3.Row) -> ActionDraft:
        return ActionDraft(
            proposal_id=row["proposal_id"],
            idempotency_key=row["idempotency_key"],
            action_type=ActionType(row["action_type"]),
            target_entity_id=row["target_entity_id"],
            payload=json.loads(row["payload_json"]),
            evidence_query_id=row["evidence_query_id"],
            policy_ref=row["policy_ref"],
            trace_id=row["trace_id"],
            status=ActionStatus(row["status"]),
            proposed_by=row["proposed_by"],
            approver=row["approver"],
            execution_receipt=row["execution_receipt"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
            executed_at=row["executed_at"],
        )

    def _get_by_idempotency_key_unlocked(self, idempotency_key: str) -> ActionDraft | None:
        cur = self._conn.execute(
            "SELECT * FROM action_proposals WHERE idempotency_key = ?",
            (idempotency_key,),
        )
        row = cur.fetchone()
        return self._row_to_draft(row) if row is not None else None

    def _get_by_proposal_id_unlocked(self, proposal_id: str) -> ActionDraft | None:
        cur = self._conn.execute(
            "SELECT * FROM action_proposals WHERE proposal_id = ?",
            (proposal_id,),
        )
        row = cur.fetchone()
        return self._row_to_draft(row) if row is not None else None

    def get_by_idempotency_key(self, idempotency_key: str) -> ActionDraft | None:
        """Fetch an existing proposal by idempotency key, or None if absent."""
        with self._lock:
            return self._get_by_idempotency_key_unlocked(idempotency_key)

    def get_by_proposal_id(self, proposal_id: str) -> ActionDraft | None:
        """Fetch an existing proposal by proposal_id, or None if absent."""
        with self._lock:
            return self._get_by_proposal_id_unlocked(proposal_id)

    def list_proposals(self, status: ActionStatus | None = None) -> list[ActionDraft]:
        """List stored proposals, optionally filtered by status."""
        with self._lock:
            if status is None:
                cur = self._conn.execute("SELECT * FROM action_proposals ORDER BY created_at ASC")
            else:
                cur = self._conn.execute(
                    "SELECT * FROM action_proposals WHERE status = ? ORDER BY created_at ASC",
                    (status.value,),
                )
            return [self._row_to_draft(row) for row in cur.fetchall()]

    def create_pending(self, draft: ActionDraft) -> tuple[ActionDraft, bool]:
        """Insert a PENDING_APPROVAL draft idempotently.

        Returns (stored_draft, created_flag). Duplicate idempotency_key returns
        the existing record with created_flag=False.
        """
        if draft.status != ActionStatus.PENDING_APPROVAL:
            raise ValueError("New proposals must start in PENDING_APPROVAL status.")
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO action_proposals (
                            proposal_id, idempotency_key, action_type, target_entity_id,
                            payload_json, evidence_query_id, policy_ref, trace_id,
                            status, proposed_by, approver, execution_receipt,
                            created_at, decided_at, executed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL, NULL)
                        """,
                        (
                            draft.proposal_id,
                            draft.idempotency_key,
                            draft.action_type.value,
                            draft.target_entity_id,
                            json.dumps(draft.payload, ensure_ascii=False, sort_keys=True),
                            draft.evidence_query_id,
                            draft.policy_ref,
                            draft.trace_id,
                            draft.status.value,
                            draft.proposed_by,
                            draft.created_at,
                        ),
                    )
                return draft, True
            except sqlite3.IntegrityError:
                existing = self._get_by_idempotency_key_unlocked(draft.idempotency_key)
                if existing is None:
                    raise
                return existing, False

    def transition_status(
        self,
        proposal_id: str,
        new_status: ActionStatus,
        *,
        approver: str,
        execution_receipt: str | None = None,
    ) -> ActionDraft:
        """Transition a PENDING_APPROVAL proposal to APPROVED_EXECUTED or REJECTED."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")
        if new_status == ActionStatus.PENDING_APPROVAL:
            raise ValueError("Cannot transition back to PENDING_APPROVAL.")

        with self._lock:
            existing = self._get_by_proposal_id_unlocked(proposal_id)
            if existing is None:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            if existing.status != ActionStatus.PENDING_APPROVAL:
                raise ValueError(
                    f"Proposal {proposal_id} is already finalized with status {existing.status.value}."
                )

            now = _utc_now_iso()
            executed_at = now if new_status == ActionStatus.APPROVED_EXECUTED else None
            receipt = execution_receipt if new_status == ActionStatus.APPROVED_EXECUTED else None

            with self._conn:
                self._conn.execute(
                    """
                    UPDATE action_proposals
                    SET status = ?, approver = ?, execution_receipt = ?,
                        decided_at = ?, executed_at = ?
                    WHERE proposal_id = ? AND status = 'PENDING_APPROVAL'
                    """,
                    (new_status.value, approver, receipt, now, executed_at, proposal_id),
                )
            updated = self._get_by_proposal_id_unlocked(proposal_id)
            if updated is None:
                raise RuntimeError(f"Failed to reload proposal {proposal_id} after transition.")
            return updated

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()


def propose_settlement_hold(
    store: ActionProposalStore,
    *,
    supplier_id: str,
    hold_amount_krw: int,
    reason: str,
    evidence_query_id: str,
    idempotency_key: str,
    proposed_by: str = "guoglestore-agent",
    policy_ref: str = "",
    trace_id: str = "",
) -> tuple[ActionDraft, bool]:
    """Create a PENDING_APPROVAL supplier settlement hold draft without executing it."""
    if hold_amount_krw <= 0:
        raise ValueError("hold_amount_krw must be positive.")
    if hold_amount_krw > SETTLEMENT_HOLD_MAX_KRW:
        raise ValueError(
            f"hold_amount_krw ({hold_amount_krw}) exceeds OKF policy cap "
            f"({SETTLEMENT_HOLD_MAX_KRW} KRW)."
        )
    if not supplier_id.strip() or not idempotency_key.strip() or not evidence_query_id.strip():
        raise ValueError("supplier_id, idempotency_key, and evidence_query_id are required.")

    draft = ActionDraft(
        proposal_id=f"PROP-HOLD-{uuid.uuid4().hex[:10].upper()}",
        idempotency_key=idempotency_key,
        action_type=ActionType.SETTLEMENT_HOLD,
        target_entity_id=supplier_id,
        payload={
            "supplier_id": supplier_id,
            "hold_amount_krw": hold_amount_krw,
            "reason": reason,
        },
        evidence_query_id=evidence_query_id,
        policy_ref=policy_ref,
        trace_id=trace_id,
        status=ActionStatus.PENDING_APPROVAL,
        proposed_by=proposed_by,
        created_at=_utc_now_iso(),
    )
    return store.create_pending(draft)


def propose_vip_coupon(
    store: ActionProposalStore,
    *,
    customer_ids: list[str],
    coupon_amount_krw: int,
    reason: str,
    evidence_query_id: str,
    idempotency_key: str,
    proposed_by: str = "guoglestore-agent",
    policy_ref: str = "",
    trace_id: str = "",
) -> tuple[ActionDraft, bool]:
    """Create a PENDING_APPROVAL VIP apology coupon draft without issuing coupons."""
    if not customer_ids:
        raise ValueError("customer_ids must be non-empty.")
    if coupon_amount_krw <= 0:
        raise ValueError("coupon_amount_krw must be positive.")
    if coupon_amount_krw > VIP_COUPON_MAX_KRW:
        raise ValueError(
            f"coupon_amount_krw ({coupon_amount_krw}) exceeds OKF policy cap "
            f"({VIP_COUPON_MAX_KRW} KRW)."
        )
    if not idempotency_key.strip() or not evidence_query_id.strip():
        raise ValueError("idempotency_key and evidence_query_id are required.")

    sorted_customers = sorted(set(customer_ids))
    draft = ActionDraft(
        proposal_id=f"PROP-COUPON-{uuid.uuid4().hex[:10].upper()}",
        idempotency_key=idempotency_key,
        action_type=ActionType.VIP_COUPON,
        target_entity_id=f"VIP-COHORT-{len(sorted_customers)}",
        payload={
            "customer_ids": sorted_customers,
            "customer_count": len(sorted_customers),
            "coupon_amount_krw": coupon_amount_krw,
            "total_budget_krw": coupon_amount_krw * len(sorted_customers),
            "reason": reason,
        },
        evidence_query_id=evidence_query_id,
        policy_ref=policy_ref,
        trace_id=trace_id,
        status=ActionStatus.PENDING_APPROVAL,
        proposed_by=proposed_by,
        created_at=_utc_now_iso(),
    )
    return store.create_pending(draft)


def build_hitl_action_graph(
    store: ActionProposalStore,
    checkpointer: MemorySaver | None = None,
    *,
    approver_verifier: ApproverAuthVerifier | None = None,
    action_executor: ExternalActionExecutor | None = None,
) -> Any:
    """Compile the LangGraph HITL Action Subgraph with interrupt() and deterministic executor."""
    verifier = approver_verifier or PrefixApproverVerifier()
    executor = action_executor or StubActionExecutor()

    def draft_proposal_node(state: ActionGraphState) -> dict[str, Any]:
        action_type = ActionType(state["action_type"])
        params = state["params"]
        proposed_by = state.get("proposed_by", "guoglestore-agent")
        policy_ref = state.get("policy_ref", "")
        trace_id = state.get("trace_id", "")

        if action_type == ActionType.SETTLEMENT_HOLD:
            draft, created = propose_settlement_hold(
                store,
                supplier_id=str(params["supplier_id"]),
                hold_amount_krw=int(params["hold_amount_krw"]),
                reason=str(params["reason"]),
                evidence_query_id=state["evidence_query_id"],
                idempotency_key=state["idempotency_key"],
                proposed_by=proposed_by,
                policy_ref=policy_ref,
                trace_id=trace_id,
            )
        else:
            draft, created = propose_vip_coupon(
                store,
                customer_ids=list(params["customer_ids"]),
                coupon_amount_krw=int(params["coupon_amount_krw"]),
                reason=str(params["reason"]),
                evidence_query_id=state["evidence_query_id"],
                idempotency_key=state["idempotency_key"],
                proposed_by=proposed_by,
                policy_ref=policy_ref,
                trace_id=trace_id,
            )

        return {
            "proposal_id": draft.proposal_id,
            "deduplicated": not created,
            "status": draft.status.value,
            "approver": draft.approver,
            "execution_receipt": draft.execution_receipt,
        }

    def route_after_draft(state: ActionGraphState) -> str:
        if state["status"] != ActionStatus.PENDING_APPROVAL.value:
            return END
        return "human_approval_gate"

    def human_approval_gate_node(state: ActionGraphState) -> dict[str, Any]:
        proposal = store.get_by_proposal_id(state["proposal_id"])
        if proposal is None:
            raise KeyError(f"Proposal not found before interrupt: {state['proposal_id']}")

        resume_payload = interrupt(
            {
                "proposal_id": proposal.proposal_id,
                "idempotency_key": proposal.idempotency_key,
                "action_type": proposal.action_type.value,
                "target_entity_id": proposal.target_entity_id,
                "payload": proposal.payload,
                "evidence_query_id": proposal.evidence_query_id,
                "policy_ref": proposal.policy_ref,
                "trace_id": proposal.trace_id,
                "status": proposal.status.value,
            }
        )
        decision = ApprovalDecision.model_validate(resume_payload)
        return {
            "decision_approved": decision.approved,
            "approver": decision.approver,
        }

    def deterministic_executor_node(state: ActionGraphState) -> dict[str, Any]:
        proposal_id = state["proposal_id"]
        approver = state.get("approver")
        if not approver:
            raise ValueError("Missing approver in deterministic executor.")

        if state.get("decision_approved"):
            proposal = store.get_by_proposal_id(proposal_id)
            if proposal is None:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            if not verifier.is_authorized(proposal.action_type, approver):
                allowed = sorted(APPROVER_ROLES_BY_ACTION[proposal.action_type])
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to approve "
                    f"{proposal.action_type.value}; allowed roles: {allowed}."
                )
            receipt = executor.execute(proposal, approver=approver)
            updated = store.transition_status(
                proposal_id,
                ActionStatus.APPROVED_EXECUTED,
                approver=approver,
                execution_receipt=receipt,
            )
        else:
            updated = store.transition_status(
                proposal_id,
                ActionStatus.REJECTED,
                approver=approver,
            )

        return {
            "status": updated.status.value,
            "approver": updated.approver,
            "execution_receipt": updated.execution_receipt,
        }

    builder = StateGraph(ActionGraphState)
    builder.add_node("draft_proposal", draft_proposal_node)
    builder.add_node("human_approval_gate", human_approval_gate_node)
    builder.add_node("deterministic_executor", deterministic_executor_node)

    builder.add_edge(START, "draft_proposal")
    builder.add_conditional_edges(
        "draft_proposal",
        route_after_draft,
        {"human_approval_gate": "human_approval_gate", END: END},
    )
    builder.add_edge("human_approval_gate", "deterministic_executor")
    builder.add_edge("deterministic_executor", END)

    return builder.compile(checkpointer=checkpointer or MemorySaver())
