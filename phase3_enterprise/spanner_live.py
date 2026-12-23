"""Live Cloud Spanner Graph Engine and CQRS OLTP ActionProposals store."""

from __future__ import annotations

import json
import os
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from phase3_enterprise.action_subgraph import (
    APPROVER_ROLES_BY_ACTION,
    DEFAULT_EXECUTION_LEASE_SECONDS,
    ActionDraft,
    ActionStatus,
    ActionType,
    _enforce_maker_checker,
    _is_authorized_approver,
    _is_lease_active,
    _utc_now_iso,
    get_allowed_approver_roles,
)
from phase3_enterprise.local_graph_engine import KST, BlastRadiusReport

REPO_ROOT = Path(__file__).resolve().parent.parent
PHASE3_DIR = REPO_ROOT / "phase3_enterprise"
DEFAULT_GQL_PATH = PHASE3_DIR / "spanner_blast_radius.gql"

DEFAULT_SPANNER_INSTANCE_ID = "guoglestore-graph"
DEFAULT_SPANNER_DATABASE_ID = "guoglestore"

_ACTION_PROPOSAL_COLUMNS = (
    "proposal_id, idempotency_key, action_type, target_entity_id, "
    "payload_json, evidence_query_id, policy_ref, trace_id, "
    "status, proposed_by, approver, execution_receipt, "
    "created_at, decided_at, executed_at, execution_lease_until, attempt_token"
)


def _open_spanner_database(
    *,
    project_id: str | None = None,
    instance_id: str | None = None,
    database_id: str | None = None,
    database_role: str | None = None,
) -> tuple[Any, Any]:
    from google.cloud import spanner

    resolved_project = (project_id or os.environ.get("GOOGLE_CLOUD_PROJECT", "")).strip()
    if not resolved_project:
        raise ValueError("GOOGLE_CLOUD_PROJECT env var or project_id is required.")
    resolved_instance = (
        instance_id or os.environ.get("SPANNER_INSTANCE_ID") or DEFAULT_SPANNER_INSTANCE_ID
    ).strip()
    resolved_database = (
        database_id or os.environ.get("SPANNER_DATABASE_ID") or DEFAULT_SPANNER_DATABASE_ID
    ).strip()
    resolved_role = (
        database_role if database_role is not None else os.environ.get("SPANNER_DATABASE_ROLE", "")
    ).strip()
    client = spanner.Client(project=resolved_project)
    instance = client.instance(resolved_instance)
    database = (
        instance.database(resolved_database, database_role=resolved_role)
        if resolved_role
        else instance.database(resolved_database)
    )
    return client, database


def _kst_month_utc_bounds(kst_month: str) -> tuple[datetime, datetime]:
    parts = kst_month.strip().split("-")
    if len(parts) != 2:
        raise ValueError(f"kst_month must be YYYY-MM, got {kst_month!r}.")
    year, month = int(parts[0]), int(parts[1])
    start_kst = datetime(year, month, 1, 0, 0, 0, tzinfo=KST)
    if month == 12:
        end_kst = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=KST)
    else:
        end_kst = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=KST)
    return start_kst.astimezone(timezone.utc), end_kst.astimezone(timezone.utc)


def _format_optional_ts(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        dt = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    return str(value)


def _parse_iso_utc(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_json_payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        return json.loads(raw)
    if isinstance(raw, dict):
        return dict(raw)
    return json.loads(json.dumps(raw))


class SpannerGraphEngine:
    """Live Cloud Spanner Graph engine mirroring LocalSupplyGraphEngine."""

    def __init__(
        self,
        database: Any | None = None,
        *,
        project_id: str | None = None,
        instance_id: str | None = None,
        database_id: str | None = None,
        database_role: str | None = None,
        gql_path: Path | None = None,
    ) -> None:
        self._client: Any | None = None
        if database is not None:
            self._database = database
        else:
            self._client, self._database = _open_spanner_database(
                project_id=project_id,
                instance_id=instance_id,
                database_id=database_id,
                database_role=database_role,
            )
        self._gql_path = gql_path or DEFAULT_GQL_PATH

    def run_raw_gql(self, *, kst_month: str = "2026-08") -> list[dict[str, Any]]:
        """Execute parameterized spanner_blast_radius.gql verbatim and return dict rows."""
        from google.cloud.spanner_v1 import param_types

        gql = self._gql_path.read_text(encoding="utf-8")
        start_utc, end_utc = _kst_month_utc_bounds(kst_month)
        with self._database.snapshot(multi_use=True) as snapshot:
            results = snapshot.execute_sql(
                gql,
                params={"start_utc": start_utc, "end_utc": end_utc},
                param_types={
                    "start_utc": param_types.TIMESTAMP,
                    "end_utc": param_types.TIMESTAMP,
                },
            )
            rows = list(results)
            field_names = [field.name for field in results.metadata.row_type.fields]
        return [dict(zip(field_names, row, strict=True)) for row in rows]

    def run_blast_radius(
        self,
        *,
        sku_id: str | None = None,
        return_reason: str = "defective",
        claim_severity: str = "high",
        kst_month: str = "2026-08",
        max_up_hops: int = 3,
        max_down_hops: int = 3,
    ) -> BlastRadiusReport:
        """Execute live Spanner ISO GQL Blast Radius traversal returning BlastRadiusReport."""
        if max_up_hops < 1 or max_down_hops < 1:
            raise ValueError("max_up_hops and max_down_hops must be >= 1")

        from google.cloud.spanner_v1 import param_types

        start_utc, end_utc = _kst_month_utc_bounds(kst_month)

        sku_filter = "AND defective_sku.sku_id = @sku_id" if sku_id is not None else ""
        detail_gql = f"""
        GRAPH GuogleStoreSupplyGraph
        MATCH
          (ret:ReturnClaim {{return_reason: @return_reason, claim_severity: @claim_severity}})
            -[:RETURN_OF_SKU]->(defective_sku:Product)
            -[:SUPPLIED_BY]->(defective_sup:Supplier)
            -[:SUBSIDIARY_OF]->{{1,{max_up_hops}}}(holding:Supplier),
          (holding)
            <-[:SUBSIDIARY_OF]-{{1,{max_down_hops}}}(sibling_sup:Supplier)
            <-[:SUPPLIED_BY]-(affected_sku:Product),
          (defective_sku)
            -[:USES_COMPONENT]->(shared_comp:SharedComponent)
            <-[:USES_COMPONENT]-(affected_sku),
          (affected_sku)
            <-[:ITEM_FOR_SKU]-(open_item:OrderItem {{item_status: 'paid'}})
            -[:ITEM_IN_ORDER]->(open_order:OrderNode {{order_status: 'paid'}})
            -[:PLACED_BY]->(vip:Customer {{membership_tier: 'vip', is_internal_test: false}})
        WHERE
          ret.requested_at >= @start_utc
          AND ret.requested_at < @end_utc
          AND open_order.ordered_at >= @start_utc
          AND open_order.ordered_at < @end_utc
          AND holding.parent_supplier_id IS NULL
          AND affected_sku.sku_id <> defective_sku.sku_id
          AND sibling_sup.supplier_id <> defective_sup.supplier_id
          {sku_filter}
        RETURN DISTINCT
          defective_sku.sku_id AS defective_sku_id,
          ret.return_id AS return_id,
          defective_sup.supplier_id AS defective_oem_supplier_id,
          holding.supplier_id AS root_holding_supplier_id,
          shared_comp.component_id AS shared_component_id,
          sibling_sup.supplier_id AS sibling_supplier_id,
          affected_sku.sku_id AS affected_sibling_sku_id,
          open_order.order_id AS open_order_id,
          vip.customer_id AS vip_customer_id
        """

        params: dict[str, Any] = {
            "return_reason": return_reason,
            "claim_severity": claim_severity,
            "start_utc": start_utc,
            "end_utc": end_utc,
        }
        param_type_map: dict[str, Any] = {
            "return_reason": param_types.STRING,
            "claim_severity": param_types.STRING,
            "start_utc": param_types.TIMESTAMP,
            "end_utc": param_types.TIMESTAMP,
        }
        if sku_id is not None:
            params["sku_id"] = sku_id
            param_type_map["sku_id"] = param_types.STRING

        with self._database.snapshot(multi_use=True) as snapshot:
            gql_rows = list(
                snapshot.execute_sql(detail_gql, params=params, param_types=param_type_map)
            )
            supplier_rows = list(
                snapshot.execute_sql(
                    "SELECT supplier_id, parent_supplier_id, owner_md FROM Suppliers"
                )
            )

        suppliers_by_id: dict[str, tuple[str | None, str]] = {
            str(sid): (str(pid) if pid is not None else None, str(md))
            for sid, pid, md in supplier_rows
        }

        defective_sku_ids: set[str] = set()
        defective_return_ids: set[str] = set()
        defective_oem_supplier_ids: set[str] = set()
        root_holding_supplier_ids: set[str] = set()
        shared_component_ids: set[str] = set()
        sibling_supplier_ids: set[str] = set()
        affected_sibling_sku_ids: set[str] = set()
        open_vip_order_ids: set[str] = set()
        affected_vip_customer_ids: set[str] = set()

        for row in gql_rows:
            (
                d_sku,
                ret_id,
                d_sup,
                holding_id,
                comp_id,
                sib_sup,
                aff_sku,
                ord_id,
                cust_id,
            ) = row
            defective_sku_ids.add(str(d_sku))
            defective_return_ids.add(str(ret_id))
            defective_oem_supplier_ids.add(str(d_sup))
            root_holding_supplier_ids.add(str(holding_id))
            shared_component_ids.add(str(comp_id))
            sibling_supplier_ids.add(str(sib_sup))
            affected_sibling_sku_ids.add(str(aff_sku))
            open_vip_order_ids.add(str(ord_id))
            affected_vip_customer_ids.add(str(cust_id))

        upward_paths: list[list[str]] = []
        for sup_id in sorted(defective_oem_supplier_ids):
            path = [sup_id]
            curr = sup_id
            for _ in range(max_up_hops):
                parent_id = suppliers_by_id.get(curr, (None, ""))[0]
                if not parent_id:
                    break
                path.append(parent_id)
                curr = parent_id
            upward_paths.append(path)

        md_contacts: dict[str, set[str]] = defaultdict(set)
        all_path_sup_ids = {sid for path in upward_paths for sid in path}
        for sup_id in (
            defective_oem_supplier_ids
            | root_holding_supplier_ids
            | sibling_supplier_ids
            | all_path_sup_ids
        ):
            owner_md = suppliers_by_id.get(sup_id, (None, ""))[1]
            if owner_md:
                md_contacts[owner_md].add(sup_id)

        sorted_affected_skus = sorted(affected_sibling_sku_ids)
        return BlastRadiusReport(
            kst_month=kst_month,
            return_reason=return_reason,
            claim_severity=claim_severity,
            defective_sku_ids=sorted(defective_sku_ids),
            defective_return_count=len(defective_return_ids),
            defective_return_ids=sorted(defective_return_ids),
            defective_oem_supplier_ids=sorted(defective_oem_supplier_ids),
            root_holding_supplier_ids=sorted(root_holding_supplier_ids),
            upward_paths=upward_paths,
            shared_component_ids=sorted(shared_component_ids),
            sibling_supplier_ids=sorted(sibling_supplier_ids),
            affected_sibling_sku_ids=sorted_affected_skus,
            shared_component_affected_sku_ids=sorted_affected_skus,
            open_vip_order_count=len(open_vip_order_ids),
            open_vip_order_ids=sorted(open_vip_order_ids),
            affected_vip_customer_count=len(affected_vip_customer_ids),
            affected_vip_customer_ids=sorted(affected_vip_customer_ids),
            owner_md_contacts={md: sorted(sids) for md, sids in sorted(md_contacts.items())},
        )

    analyze_blast_radius = run_blast_radius

    def close(self) -> None:
        """Close the Spanner client if owned by this instance."""
        if self._client is not None:
            self._client.close()


class SpannerActionProposalStore:
    """Live Cloud Spanner OLTP store mirroring ActionProposalStore with ACID transactions."""

    def __init__(
        self,
        database: Any | None = None,
        *,
        project_id: str | None = None,
        instance_id: str | None = None,
        database_id: str | None = None,
        database_role: str | None = None,
    ) -> None:
        self._client: Any | None = None
        if database is not None:
            self._database = database
        else:
            self._client, self._database = _open_spanner_database(
                project_id=project_id,
                instance_id=instance_id,
                database_id=database_id,
                database_role=database_role,
            )

    @staticmethod
    def _row_to_draft(row: Any) -> ActionDraft:
        return ActionDraft(
            proposal_id=str(row[0]),
            idempotency_key=str(row[1]),
            action_type=ActionType(str(row[2])),
            target_entity_id=str(row[3]),
            payload=_parse_json_payload(row[4]),
            evidence_query_id=str(row[5]),
            policy_ref=str(row[6] or ""),
            trace_id=str(row[7] or ""),
            status=ActionStatus(str(row[8])),
            proposed_by=str(row[9]),
            approver=str(row[10]) if row[10] is not None else None,
            execution_receipt=str(row[11]) if row[11] is not None else None,
            created_at=_format_optional_ts(row[12]) or _utc_now_iso(),
            decided_at=_format_optional_ts(row[13]),
            executed_at=_format_optional_ts(row[14]),
            execution_lease_until=_format_optional_ts(row[15]) if len(row) > 15 else None,
            attempt_token=str(row[16]) if len(row) > 16 and row[16] is not None else None,
        )

    def get_by_idempotency_key(self, idempotency_key: str) -> ActionDraft | None:
        """Fetch an existing proposal by idempotency key, or None if absent."""
        from google.cloud.spanner_v1 import param_types

        with self._database.snapshot(multi_use=True) as snapshot:
            rows = list(
                snapshot.execute_sql(
                    f"SELECT {_ACTION_PROPOSAL_COLUMNS} FROM ActionProposals "
                    "WHERE idempotency_key = @idempotency_key",
                    params={"idempotency_key": idempotency_key},
                    param_types={"idempotency_key": param_types.STRING},
                )
            )
        return self._row_to_draft(rows[0]) if rows else None

    def get_by_proposal_id(self, proposal_id: str) -> ActionDraft | None:
        """Fetch an existing proposal by proposal_id, or None if absent."""
        from google.cloud.spanner_v1 import param_types

        with self._database.snapshot(multi_use=True) as snapshot:
            rows = list(
                snapshot.execute_sql(
                    f"SELECT {_ACTION_PROPOSAL_COLUMNS} FROM ActionProposals "
                    "WHERE proposal_id = @proposal_id",
                    params={"proposal_id": proposal_id},
                    param_types={"proposal_id": param_types.STRING},
                )
            )
        return self._row_to_draft(rows[0]) if rows else None

    def list_proposals(self, status: ActionStatus | None = None) -> list[ActionDraft]:
        """List stored proposals ordered by created_at ASC, optionally filtered by status."""
        from google.cloud.spanner_v1 import param_types

        with self._database.snapshot(multi_use=True) as snapshot:
            if status is None:
                rows = list(
                    snapshot.execute_sql(
                        f"SELECT {_ACTION_PROPOSAL_COLUMNS} FROM ActionProposals "
                        "ORDER BY created_at ASC"
                    )
                )
            else:
                rows = list(
                    snapshot.execute_sql(
                        f"SELECT {_ACTION_PROPOSAL_COLUMNS} FROM ActionProposals "
                        "WHERE status = @status ORDER BY created_at ASC",
                        params={"status": status.value},
                        param_types={"status": param_types.STRING},
                    )
                )
        return [self._row_to_draft(row) for row in rows]

    def create_pending(self, draft: ActionDraft) -> tuple[ActionDraft, bool]:
        """Idempotently insert a PENDING_APPROVAL draft in a Spanner RW transaction."""
        if draft.status != ActionStatus.PENDING_APPROVAL:
            raise ValueError("New proposals must start in PENDING_APPROVAL status.")

        from google.cloud.spanner_v1 import param_types

        def _insert_txn(transaction: Any) -> tuple[ActionDraft, bool]:
            existing_rows = list(
                transaction.execute_sql(
                    f"SELECT {_ACTION_PROPOSAL_COLUMNS} FROM ActionProposals "
                    "WHERE idempotency_key = @idempotency_key",
                    params={"idempotency_key": draft.idempotency_key},
                    param_types={"idempotency_key": param_types.STRING},
                )
            )
            if existing_rows:
                return self._row_to_draft(existing_rows[0]), False

            # Omit status/approver/execution_receipt/decided_at/executed_at so Spanner FGAC
            # column-level INSERT (guoglestore_ops_proposer) enforces DEFAULT 'PENDING_APPROVAL'.
            transaction.execute_update(
                """
                INSERT INTO ActionProposals (
                    proposal_id, idempotency_key, action_type, target_entity_id,
                    payload_json, evidence_query_id, policy_ref, trace_id,
                    proposed_by, created_at
                ) VALUES (
                    @proposal_id, @idempotency_key, @action_type, @target_entity_id,
                    PARSE_JSON(@payload_json), @evidence_query_id, @policy_ref, @trace_id,
                    @proposed_by, @created_at
                )
                """,
                params={
                    "proposal_id": draft.proposal_id,
                    "idempotency_key": draft.idempotency_key,
                    "action_type": draft.action_type.value,
                    "target_entity_id": draft.target_entity_id,
                    "payload_json": json.dumps(draft.payload, ensure_ascii=False, sort_keys=True),
                    "evidence_query_id": draft.evidence_query_id,
                    "policy_ref": draft.policy_ref,
                    "trace_id": draft.trace_id,
                    "proposed_by": draft.proposed_by,
                    "created_at": _parse_iso_utc(draft.created_at),
                },
                param_types={
                    "proposal_id": param_types.STRING,
                    "idempotency_key": param_types.STRING,
                    "action_type": param_types.STRING,
                    "target_entity_id": param_types.STRING,
                    "payload_json": param_types.STRING,
                    "evidence_query_id": param_types.STRING,
                    "policy_ref": param_types.STRING,
                    "trace_id": param_types.STRING,
                    "proposed_by": param_types.STRING,
                    "created_at": param_types.TIMESTAMP,
                },
            )
            return draft, True

        try:
            return self._database.run_in_transaction(_insert_txn)
        except Exception as exc:
            if type(exc).__name__ != "AlreadyExists":
                raise
            existing = self.get_by_idempotency_key(draft.idempotency_key)
            if existing is None:
                raise
            return existing, False

    def claim_for_execution(
        self,
        proposal_id: str,
        *,
        approver: str,
        lease_seconds: int = DEFAULT_EXECUTION_LEASE_SECONDS,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Atomically claim PENDING_APPROVAL -> APPROVED_EXECUTING with lease + attempt_token."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")

        from google.cloud.spanner_v1 import param_types

        def _claim_txn(transaction: Any) -> ActionDraft:
            rows = list(
                transaction.execute_sql(
                    f"SELECT {_ACTION_PROPOSAL_COLUMNS} FROM ActionProposals "
                    "WHERE proposal_id = @proposal_id",
                    params={"proposal_id": proposal_id},
                    param_types={"proposal_id": param_types.STRING},
                )
            )
            if not rows:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            existing = self._row_to_draft(rows[0])
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to approve "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.PENDING_APPROVAL:
                raise ValueError(
                    f"Proposal {proposal_id} is already finalized with status {existing.status.value}."
                )
            bounded_lease = max(1, int(lease_seconds))
            attempt_token = uuid.uuid4().hex
            row_count = transaction.execute_update(
                """
                UPDATE ActionProposals
                SET status = @status,
                    approver = @approver,
                    decided_at = CURRENT_TIMESTAMP(),
                    execution_lease_until = TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL @lease_seconds SECOND),
                    attempt_token = @attempt_token
                WHERE proposal_id = @proposal_id
                  AND status = 'PENDING_APPROVAL'
                """,
                params={
                    "status": ActionStatus.APPROVED_EXECUTING.value,
                    "approver": approver,
                    "lease_seconds": bounded_lease,
                    "attempt_token": attempt_token,
                    "proposal_id": proposal_id,
                },
                param_types={
                    "status": param_types.STRING,
                    "approver": param_types.STRING,
                    "lease_seconds": param_types.INT64,
                    "attempt_token": param_types.STRING,
                    "proposal_id": param_types.STRING,
                },
            )
            if row_count != 1:
                raise ValueError(f"Proposal {proposal_id} was concurrently claimed.")
            reloaded = list(
                transaction.execute_sql(
                    f"SELECT {_ACTION_PROPOSAL_COLUMNS} FROM ActionProposals "
                    "WHERE proposal_id = @proposal_id",
                    params={"proposal_id": proposal_id},
                    param_types={"proposal_id": param_types.STRING},
                )
            )
            if reloaded:
                return self._row_to_draft(reloaded[0])
            now_dt = datetime.now(timezone.utc)
            return existing.model_copy(
                update={
                    "status": ActionStatus.APPROVED_EXECUTING,
                    "approver": approver,
                    "decided_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "execution_lease_until": (now_dt + timedelta(seconds=bounded_lease)).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "attempt_token": attempt_token,
                }
            )

        return self._database.run_in_transaction(_claim_txn)

    def release_execution_lease(
        self,
        proposal_id: str,
        *,
        attempt_token: str | None = None,
    ) -> None:
        """Clear an active execution lease after a synchronous ERP error so reconciliation can proceed."""
        from google.cloud.spanner_v1 import param_types

        def _release_txn(transaction: Any) -> None:
            if attempt_token is not None:
                transaction.execute_update(
                    """
                    UPDATE ActionProposals
                    SET execution_lease_until = NULL
                    WHERE proposal_id = @proposal_id
                      AND status = 'APPROVED_EXECUTING'
                      AND attempt_token = @attempt_token
                    """,
                    params={"proposal_id": proposal_id, "attempt_token": attempt_token},
                    param_types={"proposal_id": param_types.STRING, "attempt_token": param_types.STRING},
                )
            else:
                transaction.execute_update(
                    """
                    UPDATE ActionProposals
                    SET execution_lease_until = NULL
                    WHERE proposal_id = @proposal_id
                      AND status = 'APPROVED_EXECUTING'
                    """,
                    params={"proposal_id": proposal_id},
                    param_types={"proposal_id": param_types.STRING},
                )

        self._database.run_in_transaction(_release_txn)

    def reclaim_for_retry(
        self,
        proposal_id: str,
        *,
        approver: str,
        lease_seconds: int = DEFAULT_EXECUTION_LEASE_SECONDS,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Mint a fresh fencing attempt_token & lease for an expired APPROVED_EXECUTING proposal."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")

        from google.cloud.spanner_v1 import param_types

        def _reclaim_txn(transaction: Any) -> ActionDraft:
            rows = list(
                transaction.execute_sql(
                    f"SELECT {_ACTION_PROPOSAL_COLUMNS}, CURRENT_TIMESTAMP() AS spanner_now "
                    "FROM ActionProposals WHERE proposal_id = @proposal_id",
                    params={"proposal_id": proposal_id},
                    param_types={"proposal_id": param_types.STRING},
                )
            )
            if not rows:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            existing = self._row_to_draft(rows[0][:-1])
            spanner_now = rows[0][-1]
            now_dt = (
                spanner_now.astimezone(timezone.utc)
                if isinstance(spanner_now, datetime)
                else datetime.now(timezone.utc)
            )
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to retry "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.APPROVED_EXECUTING:
                raise ValueError(
                    f"Proposal {proposal_id} is not in APPROVED_EXECUTING state "
                    f"(current: {existing.status.value})."
                )
            if _is_lease_active(existing.execution_lease_until, now_utc=now_dt):
                raise ValueError(
                    f"Proposal {proposal_id} has an active execution lease until "
                    f"{existing.execution_lease_until}; retry blocked while execution is in flight."
                )
            bounded_lease = max(1, int(lease_seconds))
            lease_dt = now_dt + timedelta(seconds=bounded_lease)
            lease_iso = lease_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            new_token = uuid.uuid4().hex
            row_count = transaction.execute_update(
                """
                UPDATE ActionProposals
                SET execution_lease_until = TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL @lease_seconds SECOND),
                    attempt_token = @attempt_token
                WHERE proposal_id = @proposal_id
                  AND status = 'APPROVED_EXECUTING'
                  AND (execution_lease_until IS NULL OR execution_lease_until <= CURRENT_TIMESTAMP())
                """,
                params={
                    "lease_seconds": bounded_lease,
                    "attempt_token": new_token,
                    "proposal_id": proposal_id,
                },
                param_types={
                    "lease_seconds": param_types.INT64,
                    "attempt_token": param_types.STRING,
                    "proposal_id": param_types.STRING,
                },
            )
            if row_count != 1:
                raise ValueError(f"Proposal {proposal_id} could not be reclaimed for retry.")
            return existing.model_copy(
                update={
                    "execution_lease_until": lease_iso,
                    "attempt_token": new_token,
                }
            )

        return self._database.run_in_transaction(_reclaim_txn)

    def complete_execution(
        self,
        proposal_id: str,
        *,
        approver: str,
        execution_receipt: str,
        expected_attempt_token: str | None = None,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Finalize APPROVED_EXECUTING -> APPROVED_EXECUTED with optional attempt_token CAS."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")
        if not execution_receipt.strip():
            raise ValueError("execution_receipt must be non-empty.")

        from google.cloud.spanner_v1 import param_types

        def _complete_txn(transaction: Any) -> ActionDraft:
            rows = list(
                transaction.execute_sql(
                    f"SELECT {_ACTION_PROPOSAL_COLUMNS}, CURRENT_TIMESTAMP() AS spanner_now "
                    "FROM ActionProposals WHERE proposal_id = @proposal_id",
                    params={"proposal_id": proposal_id},
                    param_types={"proposal_id": param_types.STRING},
                )
            )
            if not rows:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            existing = self._row_to_draft(rows[0][:-1])
            spanner_now = rows[0][-1]
            now_dt = (
                spanner_now.astimezone(timezone.utc)
                if isinstance(spanner_now, datetime)
                else datetime.now(timezone.utc)
            )
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to complete "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.APPROVED_EXECUTING:
                raise ValueError(
                    f"Proposal {proposal_id} is not in APPROVED_EXECUTING state "
                    f"(current: {existing.status.value})."
                )
            if expected_attempt_token is not None and existing.attempt_token != expected_attempt_token:
                raise ValueError(
                    f"Stale attempt_token for proposal {proposal_id}; ownership was reclaimed or canceled."
                )
            if expected_attempt_token is None and _is_lease_active(
                existing.execution_lease_until, now_utc=now_dt
            ):
                raise ValueError(
                    f"Proposal {proposal_id} has an active execution lease until "
                    f"{existing.execution_lease_until}; cannot manually complete while in flight."
                )
            preserved_approver = existing.approver or approver
            now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            if expected_attempt_token is not None:
                row_count = transaction.execute_update(
                    """
                    UPDATE ActionProposals
                    SET status = @status,
                        approver = @approver,
                        execution_receipt = @execution_receipt,
                        executed_at = CURRENT_TIMESTAMP(),
                        execution_lease_until = NULL
                    WHERE proposal_id = @proposal_id
                      AND status = 'APPROVED_EXECUTING'
                      AND attempt_token = @attempt_token
                    """,
                    params={
                        "status": ActionStatus.APPROVED_EXECUTED.value,
                        "approver": preserved_approver,
                        "execution_receipt": execution_receipt,
                        "proposal_id": proposal_id,
                        "attempt_token": expected_attempt_token,
                    },
                    param_types={
                        "status": param_types.STRING,
                        "approver": param_types.STRING,
                        "execution_receipt": param_types.STRING,
                        "proposal_id": param_types.STRING,
                        "attempt_token": param_types.STRING,
                    },
                )
            else:
                row_count = transaction.execute_update(
                    """
                    UPDATE ActionProposals
                    SET status = @status,
                        approver = @approver,
                        execution_receipt = @execution_receipt,
                        executed_at = CURRENT_TIMESTAMP(),
                        execution_lease_until = NULL
                    WHERE proposal_id = @proposal_id
                      AND status = 'APPROVED_EXECUTING'
                      AND (execution_lease_until IS NULL OR execution_lease_until <= CURRENT_TIMESTAMP())
                    """,
                    params={
                        "status": ActionStatus.APPROVED_EXECUTED.value,
                        "approver": preserved_approver,
                        "execution_receipt": execution_receipt,
                        "proposal_id": proposal_id,
                    },
                    param_types={
                        "status": param_types.STRING,
                        "approver": param_types.STRING,
                        "execution_receipt": param_types.STRING,
                        "proposal_id": param_types.STRING,
                    },
                )
            if row_count != 1:
                raise ValueError(f"Proposal {proposal_id} completion rejected due to concurrent state/token change.")
            return existing.model_copy(
                update={
                    "status": ActionStatus.APPROVED_EXECUTED,
                    "approver": preserved_approver,
                    "execution_receipt": execution_receipt,
                    "executed_at": now_iso,
                    "execution_lease_until": None,
                }
            )

        return self._database.run_in_transaction(_complete_txn)

    def cancel_execution(
        self,
        proposal_id: str,
        *,
        approver: str,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Cancel a stuck APPROVED_EXECUTING proposal to REJECTED after execution lease expiry."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")

        from google.cloud.spanner_v1 import param_types

        def _cancel_txn(transaction: Any) -> ActionDraft:
            rows = list(
                transaction.execute_sql(
                    f"SELECT {_ACTION_PROPOSAL_COLUMNS}, CURRENT_TIMESTAMP() AS spanner_now "
                    "FROM ActionProposals WHERE proposal_id = @proposal_id",
                    params={"proposal_id": proposal_id},
                    param_types={"proposal_id": param_types.STRING},
                )
            )
            if not rows:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            existing = self._row_to_draft(rows[0][:-1])
            spanner_now = rows[0][-1]
            now_dt = (
                spanner_now.astimezone(timezone.utc)
                if isinstance(spanner_now, datetime)
                else datetime.now(timezone.utc)
            )
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to cancel "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.APPROVED_EXECUTING:
                raise ValueError(
                    f"Proposal {proposal_id} is not in APPROVED_EXECUTING state "
                    f"(current: {existing.status.value})."
                )
            if _is_lease_active(existing.execution_lease_until, now_utc=now_dt):
                raise ValueError(
                    f"Proposal {proposal_id} has an active execution lease until "
                    f"{existing.execution_lease_until}; cancel blocked while execution is in flight."
                )
            preserved_approver = existing.approver or approver
            decided_iso = existing.decided_at or now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            row_count = transaction.execute_update(
                """
                UPDATE ActionProposals
                SET status = @status,
                    approver = @approver,
                    execution_receipt = NULL,
                    decided_at = COALESCE(decided_at, CURRENT_TIMESTAMP()),
                    executed_at = NULL,
                    execution_lease_until = NULL,
                    attempt_token = NULL
                WHERE proposal_id = @proposal_id
                  AND status = 'APPROVED_EXECUTING'
                  AND (execution_lease_until IS NULL OR execution_lease_until <= CURRENT_TIMESTAMP())
                """,
                params={
                    "status": ActionStatus.REJECTED.value,
                    "approver": preserved_approver,
                    "proposal_id": proposal_id,
                },
                param_types={
                    "status": param_types.STRING,
                    "approver": param_types.STRING,
                    "proposal_id": param_types.STRING,
                },
            )
            if row_count != 1:
                raise ValueError(
                    f"Concurrent state or lease conflict canceling {proposal_id} "
                    f"(expected 1 updated row, got {row_count})."
                )
            return existing.model_copy(
                update={
                    "status": ActionStatus.REJECTED,
                    "approver": preserved_approver,
                    "execution_receipt": None,
                    "decided_at": decided_iso,
                    "executed_at": None,
                    "execution_lease_until": None,
                    "attempt_token": None,
                }
            )

        return self._database.run_in_transaction(_cancel_txn)

    def transition_status(
        self,
        proposal_id: str,
        new_status: ActionStatus,
        *,
        approver: str,
        execution_receipt: str | None = None,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Atomically transition PENDING_APPROVAL to APPROVED_EXECUTED or REJECTED with RBAC."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")
        if new_status == ActionStatus.PENDING_APPROVAL:
            raise ValueError("Cannot transition back to PENDING_APPROVAL.")
        if new_status == ActionStatus.APPROVED_EXECUTED and not (execution_receipt or "").strip():
            raise ValueError("execution_receipt must be non-empty when transitioning to APPROVED_EXECUTED.")

        from google.cloud.spanner_v1 import param_types

        def _transition_txn(transaction: Any) -> ActionDraft:
            rows = list(
                transaction.execute_sql(
                    f"SELECT {_ACTION_PROPOSAL_COLUMNS} FROM ActionProposals "
                    "WHERE proposal_id = @proposal_id",
                    params={"proposal_id": proposal_id},
                    param_types={"proposal_id": param_types.STRING},
                )
            )
            if not rows:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            existing = self._row_to_draft(rows[0])
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to decide "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.PENDING_APPROVAL:
                raise ValueError(
                    f"Proposal {proposal_id} is already finalized with status {existing.status.value}."
                )

            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.isoformat().replace("+00:00", "Z")
            executed_iso = now_iso if new_status == ActionStatus.APPROVED_EXECUTED else None
            receipt = (
                execution_receipt.strip()
                if new_status == ActionStatus.APPROVED_EXECUTED and execution_receipt
                else None
            )
            executed_at_expr = (
                "CURRENT_TIMESTAMP()"
                if new_status == ActionStatus.APPROVED_EXECUTED
                else "NULL"
            )

            row_count = transaction.execute_update(
                f"""
                UPDATE ActionProposals
                SET status = @status,
                    approver = @approver,
                    execution_receipt = @execution_receipt,
                    decided_at = CURRENT_TIMESTAMP(),
                    executed_at = {executed_at_expr}
                WHERE proposal_id = @proposal_id
                  AND status = 'PENDING_APPROVAL'
                """,
                params={
                    "status": new_status.value,
                    "approver": approver,
                    "execution_receipt": receipt,
                    "proposal_id": proposal_id,
                },
                param_types={
                    "status": param_types.STRING,
                    "approver": param_types.STRING,
                    "execution_receipt": param_types.STRING,
                    "proposal_id": param_types.STRING,
                },
            )
            if row_count != 1:
                raise ValueError(
                    f"Concurrent state conflict transitioning {proposal_id} "
                    f"(expected 1 updated row, got {row_count})."
                )

            return existing.model_copy(
                update={
                    "status": new_status,
                    "approver": approver,
                    "execution_receipt": receipt,
                    "decided_at": now_iso,
                    "executed_at": executed_iso,
                }
            )

        return self._database.run_in_transaction(_transition_txn)

    def delete_proposal(self, proposal_id: str) -> bool:
        """Delete a proposal row by proposal_id (used for smoke-test cleanup)."""
        from google.cloud.spanner_v1 import param_types

        def _delete_txn(transaction: Any) -> bool:
            count = transaction.execute_update(
                "DELETE FROM ActionProposals WHERE proposal_id = @proposal_id",
                params={"proposal_id": proposal_id},
                param_types={"proposal_id": param_types.STRING},
            )
            return count > 0

        return self._database.run_in_transaction(_delete_txn)

    create_or_get = create_pending
    finalize_decision = transition_status
    list_all = list_proposals

    def close(self) -> None:
        """Close the Spanner client if owned by this instance."""
        if self._client is not None:
            self._client.close()
