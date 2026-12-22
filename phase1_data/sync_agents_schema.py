"""Populate BigQuery AGENTS dataset (dbt-labs/agents_schema) or export local JSONL."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

SKILL_CONTENT = """# GuogleStore Retail SQL Analyst Skill

## Mandatory Rules
1. Timezone: Always truncate order dates in KST (`DATE_TRUNC(DATE(ordered_at, 'Asia/Seoul'), MONTH)`).
2. Internal QA Exclusion: Always join `guoglestore_raw.raw_customers` and filter `is_internal_test = FALSE`.
3. PG Webhook Deduplication: `guoglestore_raw.raw_orders` is an append-only webhook log (Aug 15, 2026 `own_app` incident). Deduplicate BEFORE joining `raw_order_items`:
   ```sql
   WITH deduped_orders AS (
     SELECT *
     FROM `<PROJECT_ID>.guoglestore_raw.raw_orders`
     QUALIFY ROW_NUMBER() OVER (
       PARTITION BY order_id
       ORDER BY updated_at DESC, order_event_id DESC
     ) = 1
   )
   ```
4. Mart-First Rule: Use `<PROJECT_ID>.guoglestore_mart.mart_retail_net_revenue_monthly` for monthly/channel/category_l1 GMV and Net Recognized Revenue. Drill down to `deduped_orders JOIN raw_order_items` only for SKU, payment_method, supplier, or company-wide distinct customer counts.
5. Non-Additive Warning: NEVER run `SUM(distinct_customers)` on `mart_retail_net_revenue_monthly`. Recount `COUNT(DISTINCT customer_id)` from deduped raw tables.
6. Korean VAT Act Art. 29(5) Formulas (all `*_krw` raw amounts are VAT 10% inclusive INT64):
   - GMV (payment month KST): `order_status IN ('paid', 'confirmed') AND item_status != 'canceled'` -> `SUM(item_gross_krw)`.
   - Order-month recognized supply: `item_status IN ('confirmed', 'returned')` -> `ROUND((item_gross_krw - item_company_coupon_krw) / 1.1)` (do NOT deduct `item_platform_coupon_krw`).
   - Completed refund supply (`completed_date` month): `refund_status = 'completed'` -> `ROUND(refund_amount_krw / 1.1)`.
   - Net Recognized Revenue: Aggregate order-month recognized supply and refund-month supply separately, then `UNION ALL` and `GROUP BY (revenue_month, channel_id, category_l1)`.
7. Lowercase Enums: All enum columns use lowercase values (`own_app`, `naver_smartstore`, `offline_store`, `electronics`, `living`, `beauty`, `vip`, `gold`, `silver`, `tosspay`, `naverpay`, `kakaopay`, `card`, `paid`, `confirmed`, `canceled`, `returned`, `defective`, `change_of_mind`, `shipping_delay`, `completed`, `pending`, `rejected`, `high`, `medium`, `low`).
"""


def build_agents_records(project_id: str = "<PROJECT_ID>") -> dict[str, list[dict[str, Any]]]:
    """Build deterministic records for the 5 BigQuery AGENTS schema tables."""
    skill_text = SKILL_CONTENT.replace("<PROJECT_ID>", project_id)

    root_rows: list[dict[str, Any]] = [
        {
            "name": "skill/guoglestore-retail-analyst",
            "type": "skill",
            "description": "Official SQL and Korean retail accounting skill for GuogleStore BigQuery datasets.",
            "content": skill_text.strip(),
            "meta": {
                "owner": "retail-data-team",
                "object_type": "skill",
                "version": "1.0.0",
                "approval_authority": "재무총괄(Finance Controller)",
            },
        },
        {
            "name": "catalog/guoglestore-datasets",
            "type": "catalog_index",
            "description": "Catalog entrypoint covering guoglestore_raw (7 sources) and guoglestore_mart (1 mart).",
            "content": (
                "Inspect AGENTS.DBT_MODEL, AGENTS.DBT_COLUMN, and AGENTS.DBT_DEPENDENCY "
                "for table grain, primary keys, lineage, and lowercase enum contracts."
            ),
            "meta": {
                "owner": "retail-data-team",
                "object_type": "catalog_index",
                "datasets": ["guoglestore_raw", "guoglestore_mart"],
            },
        },
    ]

    model_rows: list[dict[str, Any]] = [
        {
            "unique_id": "source.guoglestore.raw_stores_channels",
            "name": "raw_stores_channels",
            "database": project_id,
            "schema": "guoglestore_raw",
            "alias": "raw_stores_channels",
            "description": "Master table of GuogleStore online and offline sales channels.",
            "materialization": "source",
            "tags": ["raw", "channel", "master"],
            "meta": {
                "owner": "retail-data-team",
                "grain": "1 row per sales channel (channel_id)",
                "resource_type": "source",
                "object_type": "table",
                "primary_key": ["channel_id"],
            },
        },
        {
            "unique_id": "source.guoglestore.raw_suppliers",
            "name": "raw_suppliers",
            "database": project_id,
            "schema": "guoglestore_raw",
            "alias": "raw_suppliers",
            "description": "3-level supplier hierarchy (holding -> subsidiary -> oem) with sibling subsidiaries for Blast Radius analysis.",
            "materialization": "source",
            "tags": ["raw", "supplier", "hierarchy"],
            "meta": {
                "owner": "supply-chain-md",
                "grain": "1 row per supplier entity (supplier_id)",
                "resource_type": "source",
                "object_type": "table",
                "primary_key": ["supplier_id"],
            },
        },
        {
            "unique_id": "source.guoglestore.raw_products",
            "name": "raw_products",
            "database": project_id,
            "schema": "guoglestore_raw",
            "alias": "raw_products",
            "description": "Product SKU catalog linked to suppliers and L1/L2 retail categories.",
            "materialization": "source",
            "tags": ["raw", "product", "sku"],
            "meta": {
                "owner": "supply-chain-md",
                "grain": "1 row per SKU (sku_id)",
                "resource_type": "source",
                "object_type": "table",
                "primary_key": ["sku_id"],
            },
        },
        {
            "unique_id": "source.guoglestore.raw_customers",
            "name": "raw_customers",
            "database": project_id,
            "schema": "guoglestore_raw",
            "alias": "raw_customers",
            "description": "Customer master including membership_tier and is_internal_test QA flag.",
            "materialization": "source",
            "tags": ["raw", "customer", "pii_masked"],
            "meta": {
                "owner": "crm-team",
                "grain": "1 row per customer (customer_id)",
                "resource_type": "source",
                "object_type": "table",
                "primary_key": ["customer_id"],
            },
        },
        {
            "unique_id": "source.guoglestore.raw_orders",
            "name": "raw_orders",
            "database": project_id,
            "schema": "guoglestore_raw",
            "alias": "raw_orders",
            "description": "Append-only PG webhook order log. Contains duplicate order_id rows on 2026-08-15 (own_app); MUST deduplicate by QUALIFY ROW_NUMBER() before joining raw_order_items.",
            "materialization": "source",
            "tags": ["raw", "orders", "pg_webhook", "dedupe_required"],
            "meta": {
                "owner": "commerce-platform",
                "grain": "1 row per PG webhook event (order_event_id); deduplicate on order_id",
                "resource_type": "source",
                "object_type": "table",
                "primary_key": ["order_event_id"],
            },
        },
        {
            "unique_id": "source.guoglestore.raw_order_items",
            "name": "raw_order_items",
            "database": project_id,
            "schema": "guoglestore_raw",
            "alias": "raw_order_items",
            "description": "Order line items with exact proration matching raw_orders header totals and partial cancellation status.",
            "materialization": "source",
            "tags": ["raw", "orders", "line_item"],
            "meta": {
                "owner": "commerce-platform",
                "grain": "1 row per order line item (order_item_id)",
                "resource_type": "source",
                "object_type": "table",
                "primary_key": ["order_item_id"],
            },
        },
        {
            "unique_id": "source.guoglestore.raw_returns_claims",
            "name": "raw_returns_claims",
            "database": project_id,
            "schema": "guoglestore_raw",
            "alias": "raw_returns_claims",
            "description": "Return and CS claim events at line-item grain. Refund deduction applies only when refund_status = 'completed' in completed_date month.",
            "materialization": "source",
            "tags": ["raw", "returns", "claims"],
            "meta": {
                "owner": "cs-operations",
                "grain": "1 row per return claim (return_id)",
                "resource_type": "source",
                "object_type": "table",
                "primary_key": ["return_id"],
            },
        },
        {
            "unique_id": "model.guoglestore.mart_retail_net_revenue_monthly",
            "name": "mart_retail_net_revenue_monthly",
            "database": project_id,
            "schema": "guoglestore_mart",
            "alias": "mart_retail_net_revenue_monthly",
            "description": "Official monthly GMV and Korean VAT Act Art. 29(5) Net Recognized Revenue mart in KST (Asia/Seoul) using UNION ALL refund-month attribution.",
            "materialization": "table",
            "tags": ["mart", "finance", "certified"],
            "meta": {
                "owner": "finance-analytics",
                "grain": "1 row per (revenue_month, channel_id, category_l1)",
                "resource_type": "model",
                "object_type": "table",
                "primary_key": ["revenue_month", "channel_id", "category_l1"],
            },
        },
    ]

    column_specs: dict[str, list[tuple[str, str, str, bool]]] = {
        "source.guoglestore.raw_stores_channels": [
            ("channel_id", "STRING", "Primary key channel identifier (own_app, naver_smartstore, offline_gangnam, offline_seongsu, offline_pangyo, offline_centum).", False),
            ("channel_name", "STRING", "Korean display name of the sales channel.", False),
            ("channel_type", "STRING", "Lowercase enum: own_app, naver_smartstore, offline_store.", False),
            ("region", "STRING", "Lowercase store region: seoul_gangnam, seoul_seongsu, gyeonggi_pangyo, busan_centum, online_kr.", False),
            ("opened_date", "DATE", "Store or channel launch date.", False),
        ],
        "source.guoglestore.raw_suppliers": [
            ("supplier_id", "STRING", "Primary key supplier identifier.", False),
            ("parent_supplier_id", "STRING", "Parent supplier_id for 3-level hierarchy (NULL/empty for holding group).", True),
            ("supplier_name", "STRING", "Korean supplier corporate name.", False),
            ("owner_md", "STRING", "Responsible merchandiser identifier.", False),
            ("tier", "STRING", "Lowercase enum: holding, subsidiary, oem.", False),
        ],
        "source.guoglestore.raw_products": [
            ("sku_id", "STRING", "Primary key SKU identifier.", False),
            ("supplier_id", "STRING", "Foreign key to raw_suppliers.supplier_id.", False),
            ("product_name", "STRING", "Korean product display name.", False),
            ("category_l1", "STRING", "Lowercase enum: electronics, living, beauty.", False),
            ("category_l2", "STRING", "Lowercase sub-category name.", False),
            ("list_price_krw", "INT64", "VAT-inclusive list price in KRW.", False),
            ("cost_krw", "INT64", "Unit procurement cost in KRW.", False),
            ("shared_component_id", "STRING", "Shared hardware component lot ID (e.g. COMP-BATT-L9 battery cell lot supplied by SUP-OEM-01; COMP-NONE if non-electronic).", False),
        ],
        "source.guoglestore.raw_customers": [
            ("customer_id", "STRING", "Primary key customer identifier.", False),
            ("membership_tier", "STRING", "Lowercase enum: vip, gold, silver.", False),
            ("region", "STRING", "Lowercase customer region.", False),
            ("is_internal_test", "BOOL", "TRUE for internal QA accounts; MUST filter is_internal_test = FALSE for business metrics.", False),
            ("joined_at", "TIMESTAMP", "Customer signup timestamp (UTC).", False),
        ],
        "source.guoglestore.raw_orders": [
            ("order_event_id", "STRING", "Primary key PG webhook event ID.", False),
            ("order_id", "STRING", "Logical order ID. Deduplicate on order_id ordered by updated_at DESC, order_event_id DESC.", False),
            ("customer_id", "STRING", "Foreign key to raw_customers.customer_id.", False),
            ("channel_id", "STRING", "Foreign key to raw_stores_channels.channel_id.", False),
            ("payment_method", "STRING", "Lowercase enum: tosspay, naverpay, kakaopay, card (offline_store never uses naverpay).", False),
            ("order_status", "STRING", "Lowercase enum: paid, confirmed, canceled.", False),
            ("gross_order_amount_krw", "INT64", "VAT-inclusive order gross total before coupons; equals SUM(item_gross_krw).", False),
            ("company_coupon_krw", "INT64", "VAT-inclusive company-funded coupon discount; equals SUM(item_company_coupon_krw).", False),
            ("platform_coupon_krw", "INT64", "VAT-inclusive platform-funded coupon (>0 only on naver_smartstore); equals SUM(item_platform_coupon_krw).", False),
            ("customer_paid_krw", "INT64", "VAT-inclusive customer paid amount (= gross - company_coupon - platform_coupon).", False),
            ("ordered_at", "TIMESTAMP", "Order placement timestamp (UTC). Convert to Asia/Seoul for monthly attribution.", False),
            ("updated_at", "TIMESTAMP", "Webhook event update timestamp (UTC).", False),
        ],
        "source.guoglestore.raw_order_items": [
            ("order_item_id", "STRING", "Primary key order line-item identifier.", False),
            ("order_id", "STRING", "Foreign key to deduplicated raw_orders.order_id.", False),
            ("sku_id", "STRING", "Foreign key to raw_products.sku_id.", False),
            ("quantity", "INT64", "Ordered unit quantity.", False),
            ("unit_price_krw", "INT64", "VAT-inclusive unit price in KRW.", False),
            ("item_gross_krw", "INT64", "VAT-inclusive line gross amount (= unit_price_krw * quantity).", False),
            ("item_company_coupon_krw", "INT64", "Prorated VAT-inclusive company-funded coupon (deducted before / 1.1).", False),
            ("item_platform_coupon_krw", "INT64", "Prorated VAT-inclusive platform-funded coupon (naver_smartstore only; NOT deducted from revenue).", False),
            ("item_status", "STRING", "Lowercase enum: paid, confirmed, canceled, returned (supports partial cancellation).", False),
        ],
        "source.guoglestore.raw_returns_claims": [
            ("return_id", "STRING", "Primary key return claim identifier.", False),
            ("order_item_id", "STRING", "Foreign key to raw_order_items.order_item_id.", False),
            ("order_id", "STRING", "Foreign key to raw_orders.order_id.", False),
            ("customer_id", "STRING", "Foreign key to raw_customers.customer_id.", False),
            ("sku_id", "STRING", "Foreign key to raw_products.sku_id.", False),
            ("return_reason", "STRING", "Lowercase enum: defective, change_of_mind, shipping_delay (offline_store never has shipping_delay).", False),
            ("refund_status", "STRING", "Lowercase enum: completed, pending, rejected.", False),
            ("refund_amount_krw", "INT64", "VAT-inclusive refund base (= item_gross_krw - item_company_coupon_krw).", False),
            ("requested_at", "TIMESTAMP", "Return request timestamp (UTC).", False),
            ("completed_date", "DATE", "Refund completion date in KST; non-null ONLY when refund_status = 'completed'.", True),
            ("cs_ticket_id", "STRING", "Customer support ticket ID.", False),
            ("claim_severity", "STRING", "Lowercase enum: high, medium, low.", False),
        ],
        "model.guoglestore.mart_retail_net_revenue_monthly": [
            ("revenue_month", "DATE", "First day of KST (Asia/Seoul) accounting month.", False),
            ("channel_id", "STRING", "Sales channel identifier (own_app, naver_smartstore, offline_gangnam, offline_seongsu, offline_pangyo, offline_centum).", False),
            ("category_l1", "STRING", "Lowercase enum: electronics, living, beauty.", False),
            ("distinct_customers", "INT64", "Non-additive distinct confirmed customer count from order-month CTE (NULL in refund CTE). NEVER aggregate with SUM(distinct_customers); recount COUNT(DISTINCT customer_id) from deduped raw tables.", True),
            ("gmv_krw", "INT64", "VAT-inclusive Gross Merchandise Value in KRW (paid/confirmed orders, item_status != 'canceled').", False),
            ("net_recognized_revenue_krw", "INT64", "VAT-excluded Net Recognized Revenue supply value in KRW (order-month recognized minus refund-month completed refund via UNION ALL).", False),
            ("completed_refund_supply_krw", "INT64", "VAT-excluded completed refund supply value attributed to completed_date month.", False),
            ("company_coupon_krw", "INT64", "VAT-inclusive company-funded coupon discount on confirmed/returned items.", False),
        ],
    }

    column_rows: list[dict[str, Any]] = []
    for model_uid, cols in column_specs.items():
        for col_name, dtype, desc, is_nullable in cols:
            column_rows.append(
                {
                    "model_unique_id": model_uid,
                    "column_name": col_name,
                    "data_type": dtype,
                    "description": desc,
                    "is_nullable": is_nullable,
                    "meta": {
                        "non_additive": col_name == "distinct_customers",
                    },
                }
            )

    dependency_rows: list[dict[str, Any]] = [
        {
            "model_unique_id": "model.guoglestore.mart_retail_net_revenue_monthly",
            "depends_on_unique_id": "source.guoglestore.raw_orders",
            "dependency_type": "source",
            "meta": {"dedupe_required": True},
        },
        {
            "model_unique_id": "model.guoglestore.mart_retail_net_revenue_monthly",
            "depends_on_unique_id": "source.guoglestore.raw_order_items",
            "dependency_type": "source",
            "meta": {"grain": "line_item"},
        },
        {
            "model_unique_id": "model.guoglestore.mart_retail_net_revenue_monthly",
            "depends_on_unique_id": "source.guoglestore.raw_returns_claims",
            "dependency_type": "source",
            "meta": {"attribution": "completed_date_month_union_all"},
        },
        {
            "model_unique_id": "model.guoglestore.mart_retail_net_revenue_monthly",
            "depends_on_unique_id": "source.guoglestore.raw_customers",
            "dependency_type": "source",
            "meta": {"filter": "is_internal_test = FALSE"},
        },
        {
            "model_unique_id": "model.guoglestore.mart_retail_net_revenue_monthly",
            "depends_on_unique_id": "source.guoglestore.raw_products",
            "dependency_type": "source",
            "meta": {"join_key": "sku_id"},
        },
        {
            "model_unique_id": "source.guoglestore.raw_products",
            "depends_on_unique_id": "source.guoglestore.raw_suppliers",
            "dependency_type": "foreign_key",
            "meta": {"join_key": "supplier_id"},
        },
        {
            "model_unique_id": "source.guoglestore.raw_orders",
            "depends_on_unique_id": "source.guoglestore.raw_stores_channels",
            "dependency_type": "foreign_key",
            "meta": {"join_key": "channel_id"},
        },
        {
            "model_unique_id": "source.guoglestore.raw_orders",
            "depends_on_unique_id": "source.guoglestore.raw_customers",
            "dependency_type": "foreign_key",
            "meta": {"join_key": "customer_id"},
        },
        {
            "model_unique_id": "source.guoglestore.raw_order_items",
            "depends_on_unique_id": "source.guoglestore.raw_orders",
            "dependency_type": "foreign_key",
            "meta": {"join_key": "order_id"},
        },
        {
            "model_unique_id": "source.guoglestore.raw_order_items",
            "depends_on_unique_id": "source.guoglestore.raw_products",
            "dependency_type": "foreign_key",
            "meta": {"join_key": "sku_id"},
        },
        {
            "model_unique_id": "source.guoglestore.raw_returns_claims",
            "depends_on_unique_id": "source.guoglestore.raw_order_items",
            "dependency_type": "foreign_key",
            "meta": {"join_key": "order_item_id"},
        },
    ]

    skill_use_rows: list[dict[str, Any]] = [
        {
            "skill_name": "skill/guoglestore-retail-analyst",
            "model_unique_id": row["unique_id"],
            "usage_notes": (
                "Primary certified monthly revenue mart."
                if row["unique_id"].startswith("model.")
                else f"Raw source table for drilldown and validation ({row['name']})."
            ),
            "meta": {"priority": 1 if row["unique_id"].startswith("model.") else 2},
        }
        for row in model_rows
    ]

    return {
        "ROOT": root_rows,
        "SKILL_USE": skill_use_rows,
        "DBT_MODEL": model_rows,
        "DBT_COLUMN": column_rows,
        "DBT_DEPENDENCY": dependency_rows,
    }


def export_agents_jsonl(records: dict[str, list[dict[str, Any]]], out_dir: Path) -> None:
    """Write the 5 AGENTS tables as newline-delimited JSON files for local verification."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for table_name, rows in records.items():
        target = out_dir / f"{table_name}.jsonl"
        with target.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def sync_agents_to_bigquery(project_id: str, location: str = "US") -> dict[str, int]:
    """Create the AGENTS dataset and load all 5 uppercase tables with native JSON meta columns."""
    from google.cloud import bigquery

    client = bigquery.Client(project=project_id)
    dataset_ref = bigquery.Dataset(f"{project_id}.AGENTS")
    dataset_ref.location = location
    client.create_dataset(dataset_ref, exists_ok=True)

    schemas: dict[str, list[bigquery.SchemaField]] = {
        "ROOT": [
            bigquery.SchemaField("name", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("type", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("description", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("content", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
        "SKILL_USE": [
            bigquery.SchemaField("skill_name", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("model_unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("usage_notes", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
        "DBT_MODEL": [
            bigquery.SchemaField("unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("name", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("database", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("schema", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("alias", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("description", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("materialization", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("tags", "STRING", mode="REPEATED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
        "DBT_COLUMN": [
            bigquery.SchemaField("model_unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("column_name", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("data_type", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("description", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("is_nullable", "BOOL", mode="REQUIRED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
        "DBT_DEPENDENCY": [
            bigquery.SchemaField("model_unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("depends_on_unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("dependency_type", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
    }

    records = build_agents_records(project_id=project_id)
    counts: dict[str, int] = {}
    for table_name, rows in records.items():
        table_id = f"{project_id}.AGENTS.{table_name}"
        job_config = bigquery.LoadJobConfig(
            schema=schemas[table_name],
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        )
        job = client.load_table_from_json(rows, table_id, job_config=job_config)
        job.result()
        counts[table_name] = len(rows)
    return counts


def main() -> None:
    """CLI entrypoint for exporting local AGENTS JSONL or syncing to BigQuery."""
    parser = argparse.ArgumentParser(description="Sync GuogleStore AGENTS metadata schema.")
    parser.add_argument(
        "--dry-run-dir",
        type=Path,
        default=None,
        help="Export local JSONL files to this directory without calling BigQuery.",
    )
    parser.add_argument(
        "--project",
        type=str,
        default=os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
        help="Google Cloud project ID (defaults to GOOGLE_CLOUD_PROJECT).",
    )
    parser.add_argument(
        "--location",
        type=str,
        default="US",
        help="BigQuery dataset location.",
    )
    args = parser.parse_args()

    if args.dry_run_dir is not None:
        records = build_agents_records(project_id=args.project or "<PROJECT_ID>")
        export_agents_jsonl(records, args.dry_run_dir)
        return

    if not args.project:
        raise ValueError("GOOGLE_CLOUD_PROJECT or --project is required when not using --dry-run-dir.")
    sync_agents_to_bigquery(project_id=args.project, location=args.location)


if __name__ == "__main__":
    main()
