-- Cloud Spanner Fine-Grained Access Control (FGAC) DDL separating CQRS Proposer vs Executor roles.
-- Apply after spanner_graph_schema.sql via `gcloud spanner databases ddl update`.

CREATE ROLE guoglestore_ops_proposer;

GRANT SELECT ON TABLE
  Suppliers,
  SupplierHierarchy,
  SharedComponents,
  ProductComponents,
  Products,
  Customers,
  Orders,
  OrderItems,
  ReturnsClaims
TO ROLE guoglestore_ops_proposer;

-- Cloud Spanner Graph FGAC inherits table-level SELECT on the underlying node/edge tables above.
-- Proposer (LLM Ops Agent SA) has column-level INSERT ONLY on draft metadata columns:
-- status (DEFAULT 'PENDING_APPROVAL'), approver, execution_receipt, decided_at, and executed_at
-- are physically unwriteable by guoglestore_ops_proposer (zero UPDATE/DELETE privilege).
GRANT SELECT, INSERT (
  proposal_id,
  idempotency_key,
  action_type,
  target_entity_id,
  payload_json,
  evidence_query_id,
  policy_ref,
  trace_id,
  proposed_by,
  created_at
) ON TABLE ActionProposals
TO ROLE guoglestore_ops_proposer;

CREATE ROLE guoglestore_ops_executor;

-- Dedicated deterministic Executor SA transitions status/approver/receipt columns only after
-- verified asymmetric JWT + RBAC + maker-checker approval.
GRANT SELECT, UPDATE (
  status,
  approver,
  execution_receipt,
  decided_at,
  executed_at,
  execution_lease_until,
  attempt_token
)
ON TABLE ActionProposals
TO ROLE guoglestore_ops_executor;
