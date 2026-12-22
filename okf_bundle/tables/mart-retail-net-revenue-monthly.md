---
title: "mart_retail_net_revenue_monthly 운영 가이드"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T09:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-09-20T10:00:00Z"
  by: "process:dbt-ci"
lob_scope: ["finance"]
tags: ["table", "mart", "non_additive"]
---

# `guoglestore_mart.mart_retail_net_revenue_monthly`

- BigQuery URI: `bigquery://<PROJECT_ID>/guoglestore_mart/mart_retail_net_revenue_monthly`
- 그레인(Grain): 1 row per `(revenue_month, channel_id, category_l1)` (KST `Asia/Seoul` 월초 `DATE`)
- 정책 승인 주체: 재무총괄(Finance Controller) / 스키마 검증: `process:dbt-ci`

## 사용 원칙 및 주의사항
1. **마트 우선 조회**: 월별·채널별·카테고리 대분류(`electronics`, `living`, `beauty`) GMV 및 순매출은 이 마트를 우선 조회합니다.
2. **Non-additive `distinct_customers` 합산 금지**: `distinct_customers`는 주문월 구매확정 고객 CTE에서 산출(반품 CTE `NULL`)된 비가산(Non-additive) 지표입니다. 전사 또는 다중 채널·카테고리 순고객 수나 전사 ARPU를 계산할 때 **`SUM(distinct_customers)`를 사용하지 말고** 원천 `deduped_orders JOIN raw_order_items`에서 `COUNT(DISTINCT customer_id)`를 재집계해야 합니다[^1].
3. **원천 이탈 조건**: SKU별, `payment_method`(`tosspay`, `naverpay`, `kakaopay`, `card`)별, 공급사(`raw_suppliers`)별, 반품 사유(`defective`, `change_of_mind`, `shipping_delay`)별 분석은 원천 테이블로 내려가야 합니다.

[^1]: 동일 고객이 같은 달에 여러 채널(`own_app`, `offline_gangnam`)이나 여러 카테고리(`electronics`, `living`)에서 구매할 수 있어 단순 합산 시 고객 수가 중복 계상됩니다.
