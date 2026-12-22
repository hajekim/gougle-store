---
title: "GMV (Gross Merchandise Value, 거래액)"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T09:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-09-20T10:00:00Z"
  by: "human:finance-controller"
lob_scope: ["finance"]
tags: ["metric", "gmv", "vat_inclusive"]
---

# GMV (거래액, VAT 포함)

- 승인 주체: 재무총괄(Finance Controller)
- 공식 마트: `bigquery://<PROJECT_ID>/guoglestore_mart/mart_retail_net_revenue_monthly` (`gmv_krw`)
- 원천 테이블: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orders`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_order_items`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_customers`

## 산출 공식 및 계약
1. **타임존**: `Asia/Seoul` (KST) 기준 `DATE_TRUNC(DATE(ordered_at, 'Asia/Seoul'), MONTH)`.
2. **사내 QA 제외**: `is_internal_test = FALSE`.
3. **PG 중복 제거**: `raw_orders`에서 `QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY updated_at DESC, order_event_id DESC) = 1` 선적용 필수[^1].
4. **대상 및 합산**: `order_status IN ('paid', 'confirmed') AND item_status != 'canceled'` 조건을 만족하는 라인 아이템의 `SUM(item_gross_krw)` (쿠폰 차감 전, VAT 10% 포함 정수 KRW).
5. 부분취소 주문에서 `item_status = 'canceled'`인 라인만 제외하며, 동일 주문의 정상(`paid`, `confirmed`, `returned`) 라인은 GMV에 포함됩니다.

[^1]: 2026-08-15 `own_app` PG 웹훅 중복 미제거 시 GMV가 4,535,000 KRW 과대계상됩니다.
