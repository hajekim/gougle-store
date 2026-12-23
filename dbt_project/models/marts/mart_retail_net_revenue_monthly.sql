{{ config(
    materialized='table',
    schema='guoglestore_mart',
    tags=['mart', 'finance', 'certified']
) }}

WITH deduped_orders AS (
    SELECT *
    FROM {{ source('guoglestore_raw', 'raw_orders') }}
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY order_id
        ORDER BY updated_at DESC, order_event_id DESC
    ) = 1
),
gmv_order_month_cte AS (
    SELECT
        {{ kst_month_start('o.ordered_at') }} AS revenue_month,
        o.channel_id,
        p.category_l1,
        CAST(NULL AS {{ int64_type() }}) AS distinct_customers,
        COALESCE(
            SUM(
                CASE
                    WHEN o.order_status IN ('paid', 'confirmed') AND i.item_status != 'canceled'
                    THEN i.item_gross_krw
                    ELSE 0
                END
            ),
            0
        ) AS gmv_krw,
        CAST(0 AS {{ int64_type() }}) AS recognized_supply_krw,
        CAST(0 AS {{ int64_type() }}) AS completed_refund_supply_krw,
        CAST(0 AS {{ int64_type() }}) AS company_coupon_krw
    FROM deduped_orders o
    JOIN {{ source('guoglestore_raw', 'raw_customers') }} c
        ON o.customer_id = c.customer_id
    JOIN {{ source('guoglestore_raw', 'raw_order_items') }} i
        ON o.order_id = i.order_id
    JOIN {{ source('guoglestore_raw', 'raw_products') }} p
        ON i.sku_id = p.sku_id
    WHERE c.is_internal_test = FALSE
    GROUP BY 1, 2, 3
),
recognized_confirm_month_cte AS (
    SELECT
        {{ kst_month_start('i.confirmed_at') }} AS revenue_month,
        o.channel_id,
        p.category_l1,
        NULLIF(COUNT(DISTINCT o.customer_id), 0) AS distinct_customers,
        CAST(0 AS {{ int64_type() }}) AS gmv_krw,
        COALESCE(
            SUM({{ round_vat_supply('i.item_gross_krw - i.item_company_coupon_krw') }}),
            0
        ) AS recognized_supply_krw,
        CAST(0 AS {{ int64_type() }}) AS completed_refund_supply_krw,
        COALESCE(SUM(i.item_company_coupon_krw), 0) AS company_coupon_krw
    FROM deduped_orders o
    JOIN {{ source('guoglestore_raw', 'raw_customers') }} c
        ON o.customer_id = c.customer_id
    JOIN {{ source('guoglestore_raw', 'raw_order_items') }} i
        ON o.order_id = i.order_id
    JOIN {{ source('guoglestore_raw', 'raw_products') }} p
        ON i.sku_id = p.sku_id
    WHERE c.is_internal_test = FALSE
      AND i.item_status IN ('confirmed', 'returned')
      AND i.confirmed_at IS NOT NULL
    GROUP BY 1, 2, 3
),
refund_month_cte AS (
    SELECT
        {{ month_start('r.completed_date') }} AS revenue_month,
        o.channel_id,
        p.category_l1,
        CAST(NULL AS {{ int64_type() }}) AS distinct_customers,
        CAST(0 AS {{ int64_type() }}) AS gmv_krw,
        CAST(0 AS {{ int64_type() }}) AS recognized_supply_krw,
        COALESCE(
            SUM({{ round_vat_supply('r.refund_amount_krw') }}),
            0
        ) AS completed_refund_supply_krw,
        CAST(0 AS {{ int64_type() }}) AS company_coupon_krw
    FROM {{ source('guoglestore_raw', 'raw_returns_claims') }} r
    JOIN deduped_orders o
        ON r.order_id = o.order_id
    JOIN {{ source('guoglestore_raw', 'raw_customers') }} c
        ON r.customer_id = c.customer_id
    JOIN {{ source('guoglestore_raw', 'raw_products') }} p
        ON r.sku_id = p.sku_id
    WHERE c.is_internal_test = FALSE
      AND r.refund_status = 'completed'
      AND r.completed_date IS NOT NULL
    GROUP BY 1, 2, 3
),
combined AS (
    SELECT * FROM gmv_order_month_cte
    UNION ALL
    SELECT * FROM recognized_confirm_month_cte
    UNION ALL
    SELECT * FROM refund_month_cte
)
SELECT
    revenue_month,
    channel_id,
    category_l1,
    MAX(distinct_customers) AS distinct_customers,
    CAST(SUM(gmv_krw) AS {{ int64_type() }}) AS gmv_krw,
    CAST(SUM(recognized_supply_krw) - SUM(completed_refund_supply_krw) AS {{ int64_type() }}) AS net_recognized_revenue_krw,
    CAST(SUM(completed_refund_supply_krw) AS {{ int64_type() }}) AS completed_refund_supply_krw,
    CAST(SUM(company_coupon_krw) AS {{ int64_type() }}) AS company_coupon_krw
FROM combined
GROUP BY 1, 2, 3
HAVING SUM(combined.gmv_krw) != 0
    OR SUM(combined.recognized_supply_krw) != 0
    OR SUM(combined.completed_refund_supply_krw) != 0
ORDER BY 1, 2, 3
