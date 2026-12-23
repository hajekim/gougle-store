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
1. Timezone & Attribution Axis (`Asia/Seoul` KST):
   - GMV (payment/order month): `DATE_TRUNC(DATE(o.ordered_at, 'Asia/Seoul'), MONTH)`.
   - Recognized revenue & distinct confirmed customers (purchase-confirmation month): `DATE_TRUNC(DATE(i.confirmed_at, 'Asia/Seoul'), MONTH)` where `i.item_status IN ('confirmed', 'returned') AND i.confirmed_at IS NOT NULL`.
   - Completed refund deduction (refund-completion month): `DATE_TRUNC(r.completed_date, MONTH)` where `r.refund_status = 'completed' AND r.completed_date IS NOT NULL`.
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
4. Mart-First Rule: Use `<PROJECT_ID>.guoglestore_mart.mart_retail_net_revenue_monthly` for monthly/channel/category_l1 GMV and Net Recognized Revenue. Drill down to `deduped_orders JOIN raw_order_items` only for SKU, payment_method, supplier, or company-wide distinct customer counts (filtering by `i.confirmed_at` in KST).
5. Non-Additive Warning: NEVER run `SUM(distinct_customers)` on `mart_retail_net_revenue_monthly`. Recount `COUNT(DISTINCT o.customer_id)` from deduped raw tables filtered by `DATE_TRUNC(DATE(i.confirmed_at, 'Asia/Seoul'), MONTH)`.
6. Korean VAT Act Art. 29(3), 29(5), 30 (Art. 29(7) fallback) & Management-Accounting Formulas (raw order/return `*_krw` amounts and `raw_products.list_price_krw` are VAT 10% inclusive INT64, whereas `raw_products.cost_krw` is VAT-exclusive unit procurement cost and MUST NOT be divided by `1.1`; Art. 29(5) excludes seller coupons & returns, Art. 29(3)/30 backs out supply value via exact `NUMERIC '1.1'` division with company-standard `ROUND_HALF_AWAY_FROM_ZERO`):
   - GMV (`ordered_at` KST month): `o.order_status IN ('paid', 'confirmed') AND i.item_status != 'canceled'` -> `SUM(i.item_gross_krw)`. (`raw_orders` header totals are pre-partial-cancellation; always aggregate line items.)
   - Confirmation-month recognized supply (`i.confirmed_at` KST month): `i.item_status IN ('confirmed', 'returned') AND i.confirmed_at IS NOT NULL` -> `CAST(ROUND(CAST((i.item_gross_krw - i.item_company_coupon_krw) AS NUMERIC) / NUMERIC '1.1', 0, 'ROUND_HALF_AWAY_FROM_ZERO') AS INT64)` (do NOT deduct `item_platform_coupon_krw`).
   - Completed refund supply (`r.completed_date` month): `r.refund_status = 'completed'` -> `CAST(ROUND(CAST(r.refund_amount_krw AS NUMERIC) / NUMERIC '1.1', 0, 'ROUND_HALF_AWAY_FROM_ZERO') AS INT64)` (`refund_amount_krw = item_gross_krw - item_company_coupon_krw`, seller-side revenue reversal base including platform-coupon clawback on `naver_smartstore`).
   - Net Recognized Revenue: Aggregate GMV (`ordered_at`), confirmation-month recognized supply (`confirmed_at`), and refund-month supply (`completed_date`) separately (3-CTE), then `UNION ALL` and `GROUP BY`. (Completion-month return deduction follows internal management accounting and VAT amendment timing; statutory K-IFRS 1115 statements separately accrue month-end refund liabilities.)
7. Lowercase Enums: All enum columns use lowercase values (`own_app`, `naver_smartstore`, `offline_store`, `electronics`, `living`, `beauty`, `vip`, `gold`, `silver`, `tosspay`, `naverpay`, `kakaopay`, `card`, `paid`, `confirmed`, `canceled`, `returned`, `defective`, `change_of_mind`, `shipping_delay`, `completed`, `pending`, `rejected`, `high`, `medium`, `low`).
