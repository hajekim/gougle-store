---
skill_name: "skill/guoglestore-retail-analyst"
skill_type: "skill"
skill_description: "Official SQL and Korean retail accounting skill for GuogleStore BigQuery datasets."
skill_meta:
  owner: "retail-data-team"
  object_type: "skill"
  version: "1.0.0"
  approval_authority: "재무총괄(Finance Controller)"
catalog_name: "catalog/guoglestore-datasets"
catalog_type: "catalog_index"
catalog_description: "Catalog entrypoint covering guoglestore_raw (7 sources) and guoglestore_mart (1 mart)."
catalog_content: "Inspect AGENTS.DBT_MODEL, AGENTS.DBT_COLUMN, and AGENTS.DBT_DEPENDENCY for table grain, primary keys, lineage, and lowercase enum contracts."
catalog_meta:
  owner: "retail-data-team"
  object_type: "catalog_index"
  datasets:
    - "guoglestore_raw"
    - "guoglestore_mart"
---
# GuogleStore Retail SQL Analyst Skill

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
