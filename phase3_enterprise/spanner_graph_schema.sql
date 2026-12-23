-- Official Google Cloud Spanner Graph DDL (GoogleSQL dialect, Enterprise / Enterprise Plus)
-- Note: Cloud Spanner Emulator does not support CREATE PROPERTY GRAPH or ISO GQL.

CREATE TABLE Suppliers (
  supplier_id STRING(64) NOT NULL,
  parent_supplier_id STRING(64),
  supplier_name STRING(256) NOT NULL,
  owner_md STRING(128) NOT NULL,
  tier STRING(32) NOT NULL,
  CONSTRAINT fk_suppliers_parent
    FOREIGN KEY (parent_supplier_id) REFERENCES Suppliers (supplier_id)
) PRIMARY KEY (supplier_id);

CREATE TABLE SupplierHierarchy (
  child_supplier_id STRING(64) NOT NULL,
  parent_supplier_id STRING(64) NOT NULL,
  CONSTRAINT fk_hierarchy_child
    FOREIGN KEY (child_supplier_id) REFERENCES Suppliers (supplier_id),
  CONSTRAINT fk_hierarchy_parent
    FOREIGN KEY (parent_supplier_id) REFERENCES Suppliers (supplier_id)
) PRIMARY KEY (child_supplier_id, parent_supplier_id);

CREATE TABLE SharedComponents (
  component_id STRING(64) NOT NULL,
  component_name STRING(256) NOT NULL,
  supplier_id STRING(64) NOT NULL,
  lot_code STRING(64) NOT NULL,
  CONSTRAINT fk_components_supplier
    FOREIGN KEY (supplier_id) REFERENCES Suppliers (supplier_id)
) PRIMARY KEY (component_id);

CREATE TABLE Products (
  sku_id STRING(64) NOT NULL,
  supplier_id STRING(64) NOT NULL,
  product_name STRING(256) NOT NULL,
  category_l1 STRING(64) NOT NULL,
  category_l2 STRING(64) NOT NULL,
  list_price_krw INT64 NOT NULL,
  cost_krw INT64 NOT NULL,
  CONSTRAINT fk_products_supplier
    FOREIGN KEY (supplier_id) REFERENCES Suppliers (supplier_id)
) PRIMARY KEY (sku_id);

CREATE TABLE ProductComponents (
  sku_id STRING(64) NOT NULL,
  component_id STRING(64) NOT NULL,
  component_role STRING(64) NOT NULL DEFAULT ('primary_bom'),
  CONSTRAINT fk_prod_comp_sku
    FOREIGN KEY (sku_id) REFERENCES Products (sku_id),
  CONSTRAINT fk_prod_comp_component
    FOREIGN KEY (component_id) REFERENCES SharedComponents (component_id)
) PRIMARY KEY (sku_id, component_id);

CREATE TABLE Customers (
  customer_id STRING(64) NOT NULL,
  membership_tier STRING(32) NOT NULL,
  region STRING(64) NOT NULL,
  is_internal_test BOOL NOT NULL,
  joined_at TIMESTAMP NOT NULL
) PRIMARY KEY (customer_id);

CREATE TABLE Orders (
  order_id STRING(64) NOT NULL,
  customer_id STRING(64) NOT NULL,
  channel_id STRING(64) NOT NULL,
  payment_method STRING(32) NOT NULL,
  order_status STRING(32) NOT NULL,
  gross_order_amount_krw INT64 NOT NULL,
  company_coupon_krw INT64 NOT NULL,
  platform_coupon_krw INT64 NOT NULL,
  customer_paid_krw INT64 NOT NULL,
  ordered_at TIMESTAMP NOT NULL,
  updated_at TIMESTAMP NOT NULL,
  CONSTRAINT fk_orders_customer
    FOREIGN KEY (customer_id) REFERENCES Customers (customer_id)
) PRIMARY KEY (order_id);

CREATE TABLE OrderItems (
  order_item_id STRING(64) NOT NULL,
  order_id STRING(64) NOT NULL,
  sku_id STRING(64) NOT NULL,
  quantity INT64 NOT NULL,
  unit_price_krw INT64 NOT NULL,
  item_gross_krw INT64 NOT NULL,
  item_company_coupon_krw INT64 NOT NULL,
  item_platform_coupon_krw INT64 NOT NULL,
  item_status STRING(32) NOT NULL,
  confirmed_at TIMESTAMP,
  CONSTRAINT fk_order_items_order
    FOREIGN KEY (order_id) REFERENCES Orders (order_id),
  CONSTRAINT fk_order_items_sku
    FOREIGN KEY (sku_id) REFERENCES Products (sku_id)
) PRIMARY KEY (order_item_id);

CREATE TABLE ReturnsClaims (
  return_id STRING(64) NOT NULL,
  order_item_id STRING(64) NOT NULL,
  order_id STRING(64) NOT NULL,
  customer_id STRING(64) NOT NULL,
  sku_id STRING(64) NOT NULL,
  return_reason STRING(64) NOT NULL,
  refund_status STRING(32) NOT NULL,
  refund_amount_krw INT64 NOT NULL,
  requested_at TIMESTAMP NOT NULL,
  completed_date DATE,
  cs_ticket_id STRING(64) NOT NULL,
  claim_severity STRING(32) NOT NULL,
  CONSTRAINT fk_returns_item
    FOREIGN KEY (order_item_id) REFERENCES OrderItems (order_item_id),
  CONSTRAINT fk_returns_order
    FOREIGN KEY (order_id) REFERENCES Orders (order_id),
  CONSTRAINT fk_returns_customer
    FOREIGN KEY (customer_id) REFERENCES Customers (customer_id),
  CONSTRAINT fk_returns_sku
    FOREIGN KEY (sku_id) REFERENCES Products (sku_id)
) PRIMARY KEY (return_id);

CREATE TABLE ActionProposals (
  proposal_id STRING(64) NOT NULL,
  idempotency_key STRING(128) NOT NULL,
  action_type STRING(64) NOT NULL,
  target_entity_id STRING(128) NOT NULL,
  payload_json JSON NOT NULL,
  evidence_query_id STRING(128) NOT NULL,
  policy_ref STRING(256) NOT NULL DEFAULT (''),
  trace_id STRING(128) NOT NULL DEFAULT (''),
  status STRING(32) NOT NULL DEFAULT ('PENDING_APPROVAL'),
  proposed_by STRING(128) NOT NULL,
  approver STRING(128),
  execution_receipt STRING(128),
  created_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true),
  decided_at TIMESTAMP,
  executed_at TIMESTAMP,
  execution_lease_until TIMESTAMP,
  attempt_token STRING(64),
  CONSTRAINT ck_action_type
    CHECK (action_type IN ('SETTLEMENT_HOLD', 'VIP_COUPON')),
  CONSTRAINT ck_action_status
    CHECK (status IN ('PENDING_APPROVAL', 'APPROVED_EXECUTING', 'APPROVED_EXECUTED', 'REJECTED')),
  CONSTRAINT ck_action_approver_required
    CHECK (status = 'PENDING_APPROVAL' OR approver IS NOT NULL),
  CONSTRAINT ck_action_receipt_required
    CHECK (status != 'APPROVED_EXECUTED' OR execution_receipt IS NOT NULL)
) PRIMARY KEY (proposal_id);

CREATE UNIQUE INDEX idx_action_proposals_idempotency
  ON ActionProposals (idempotency_key);

CREATE PROPERTY GRAPH GuogleStoreSupplyGraph
  NODE TABLES (
    Suppliers
      KEY (supplier_id)
      LABEL Supplier PROPERTIES ALL COLUMNS,
    Products
      KEY (sku_id)
      LABEL Product PROPERTIES ALL COLUMNS,
    SharedComponents
      KEY (component_id)
      LABEL SharedComponent PROPERTIES ALL COLUMNS,
    Customers
      KEY (customer_id)
      LABEL Customer PROPERTIES ALL COLUMNS,
    Orders
      KEY (order_id)
      LABEL OrderNode PROPERTIES ALL COLUMNS,
    OrderItems
      KEY (order_item_id)
      LABEL OrderItem PROPERTIES ALL COLUMNS,
    ReturnsClaims
      KEY (return_id)
      LABEL ReturnClaim PROPERTIES ALL COLUMNS
  )
  EDGE TABLES (
    SupplierHierarchy
      KEY (child_supplier_id, parent_supplier_id)
      SOURCE KEY (child_supplier_id) REFERENCES Suppliers (supplier_id)
      DESTINATION KEY (parent_supplier_id) REFERENCES Suppliers (supplier_id)
      LABEL SUBSIDIARY_OF,
    Products AS ProductSuppliedBy
      KEY (sku_id)
      SOURCE KEY (sku_id) REFERENCES Products (sku_id)
      DESTINATION KEY (supplier_id) REFERENCES Suppliers (supplier_id)
      LABEL SUPPLIED_BY,
    ProductComponents
      KEY (sku_id, component_id)
      SOURCE KEY (sku_id) REFERENCES Products (sku_id)
      DESTINATION KEY (component_id) REFERENCES SharedComponents (component_id)
      LABEL USES_COMPONENT,
    SharedComponents AS ComponentSuppliedBy
      KEY (component_id)
      SOURCE KEY (component_id) REFERENCES SharedComponents (component_id)
      DESTINATION KEY (supplier_id) REFERENCES Suppliers (supplier_id)
      LABEL COMPONENT_SUPPLIED_BY,
    ReturnsClaims AS ReturnForSku
      KEY (return_id)
      SOURCE KEY (return_id) REFERENCES ReturnsClaims (return_id)
      DESTINATION KEY (sku_id) REFERENCES Products (sku_id)
      LABEL RETURN_OF_SKU,
    OrderItems AS ItemForSku
      KEY (order_item_id)
      SOURCE KEY (order_item_id) REFERENCES OrderItems (order_item_id)
      DESTINATION KEY (sku_id) REFERENCES Products (sku_id)
      LABEL ITEM_FOR_SKU,
    OrderItems AS ItemInOrder
      KEY (order_item_id)
      SOURCE KEY (order_item_id) REFERENCES OrderItems (order_item_id)
      DESTINATION KEY (order_id) REFERENCES Orders (order_id)
      LABEL ITEM_IN_ORDER,
    Orders AS OrderPlacedBy
      KEY (order_id)
      SOURCE KEY (order_id) REFERENCES Orders (order_id)
      DESTINATION KEY (customer_id) REFERENCES Customers (customer_id)
      LABEL PLACED_BY
  );
