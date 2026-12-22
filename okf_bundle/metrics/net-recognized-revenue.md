---
okf_version: "0.3"
title: "순매출 (Net Recognized Revenue, 공급가액)"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T09:00:00Z"
  by: "okf-curator"
verified:
  at: "2026-09-20T10:00:00Z"
  by: "재무총괄(Finance Controller)"
tags: ["metric", "net_revenue", "vat_excluded", "union_all"]
---

# 순매출 (Net Recognized Revenue, VAT 제외 공급가액)

- 승인 주체: 재무총괄(Finance Controller)
- 공식 마트: `bigquery://<PROJECT_ID>/guoglestore_mart/mart_retail_net_revenue_monthly` (`net_recognized_revenue_krw`)
- 원천 테이블: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orders`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_order_items`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_returns_claims`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_customers`

## 한국 부가가치세법 제29조 제5항 공식
1. **주문월 인식 매출 CTE (`Asia/Seoul` KST 기준)**:
   - `is_internal_test = FALSE`, PG 중복 제거 후 `item_status IN ('confirmed', 'returned')` 대상.
   - `ROUND((item_gross_krw - item_company_coupon_krw) / 1.1)` (자사 부담 쿠폰인 매출에누리를 VAT 포함가에서 선차감 후 `/ 1.1` 정수 반올림).
   - 플랫폼 부담 쿠폰(`item_platform_coupon_krw`, `naver_smartstore` 전용)은 플랫폼 정산 보전액이므로 **절대 차감하지 않음**.
2. **반품완료월 차감 매출 CTE (`completed_date` 월 기준)**:
   - `refund_status = 'completed'` 대상 (`pending`, `rejected` 제외; `completed_date`는 `completed`일 때만 non-null).
   - `ROUND(refund_amount_krw / 1.1)` (`refund_amount_krw = item_gross_krw - item_company_coupon_krw`, VAT 포함).
3. **`UNION ALL` 합산**:
   - 주문월 인식 매출 CTE와 반품완료월 차감 CTE를 `(revenue_month, channel_id, category_l1)`로 각각 집계한 뒤 **`UNION ALL` 후 `GROUP BY`**로 `주문월 인식 매출 - 반품완료월 차감 매출`을 산출합니다[^1].
4. **Non-additive `distinct_customers` 규칙**:
   - `distinct_customers`는 주문월 구매확정 고객 CTE에서만 산출하며 반품 CTE에서는 `NULL`입니다. 채널·카테고리 간 `SUM(distinct_customers)` 합산을 금지합니다.

[^1]: 반품 완료월(`completed_date`)과 원 주문월(`ordered_at` KST)이 다른 교차월 반품이 존재하므로 `LEFT JOIN` 단순 차감이 아닌 `UNION ALL` 패턴이 필수입니다.
