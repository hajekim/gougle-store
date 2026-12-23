---
title: "순매출 (Net Recognized Revenue, 공급가액)"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-12-22T01:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-12-22T02:00:00Z"
  by: "human:finance-controller"
lob_scope: ["finance"]
tags: ["metric", "net_revenue", "vat_excluded", "union_all"]
---

# 순매출 (Net Recognized Revenue, VAT 제외 공급가액)

- 승인 주체: 재무총괄(Finance Controller)
- 공식 마트: `bigquery://<PROJECT_ID>/guoglestore_mart/mart_retail_net_revenue_monthly` (`net_recognized_revenue_krw`)
- 원천 테이블: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orders`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_order_items`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_returns_claims`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_customers`

## 산출 근거 분리 (세법 vs 사내 관리회계 기준)
- **공급가액 산출 (부가가치세법 제29조 제3항·제5항·제30조)**: 자사 부담 쿠폰(`item_company_coupon_krw`)은 부가가치세법 제29조 제5항 제1호상 매출에누리이므로 VAT 포함가에서 선차감하고, 제29조 제3항·제30조(불분명 시 제29조 제7항 100/110 역산)에 따라 공급대가에서 `NUMERIC '1.1'`로 나누어 사내 원 단위 반올림(`ROUND_HALF_AWAY_FROM_ZERO`)으로 공급가액을 산출합니다. 국고금 관리법 제47조 제2항 원 미만 절사와 비교하면 2026년 8월 기준 사내 기준(`ROUND_HALF_AWAY_FROM_ZERO`)이 공급가액 직접 절사(`TRUNC(공급대가/1.1)`) 대비 인식 매출 `+88 KRW`(순매출 `+77 KRW`) 높고, 한국 B2C 표준 역산(`공급대가 - TRUNC(공급대가/11)`) 대비 인식 매출 `-112 KRW`(순매출 `-107 KRW`) 낮습니다. 플랫폼 부담 쿠폰(`item_platform_coupon_krw`)은 사내 정책상 정산 보전액으로 보아 차감하지 않습니다(오픈마켓 플랫폼 사업자의 중개수수료 에누리를 다룬 대법원 2014두298 판례와 별개로, 입점 판매자 기준 상품 공급가액 직접 감액 여부에 따라 별도 검토합니다).
- **매출 인식 및 반품 차감 시점 (사내 관리회계 · 부가세 수정 기준)**: 결제 완료(`paid`)가 아닌 구매확정일(`raw_order_items.confirmed_at` KST 월)에 수익을 인식하고, 반품 환불 완료일(`completed_date` 월)에 차감합니다. 법정 K-IFRS 1115 재무제표 결산 시에는 월말 배송완료·인도 기준 통제 이전 시점(문단 31·38) 컷오프 조정과 기말 반품충당부채(Refund Liability)를 별도 계상합니다.

## 산출 공식
1. **구매확정월 인식 매출 CTE (`i.confirmed_at` `Asia/Seoul` KST 월 기준)**:
   - `is_internal_test = FALSE`, PG 중복 제거 후 `item_status IN ('confirmed', 'returned') AND confirmed_at IS NOT NULL` 대상.
   - `CAST(ROUND(CAST((item_gross_krw - item_company_coupon_krw) AS NUMERIC) / NUMERIC '1.1', 0, 'ROUND_HALF_AWAY_FROM_ZERO') AS INT64)` (자사 부담 쿠폰 선차감 후 `NUMERIC '1.1'` 정밀 반올림).
   - 플랫폼 부담 쿠폰(`item_platform_coupon_krw`, `naver_smartstore` 전용)은 플랫폼 정산 보전액이므로 **차감하지 않음**.
2. **반품완료월 차감 매출 CTE (`completed_date` 월 기준)**:
   - `refund_status = 'completed'` 대상 (`pending`, `rejected` 제외; `completed_date`는 `completed`일 때만 non-null).
   - `CAST(ROUND(CAST(refund_amount_krw AS NUMERIC) / NUMERIC '1.1', 0, 'ROUND_HALF_AWAY_FROM_ZERO') AS INT64)` (`refund_amount_krw = item_gross_krw - item_company_coupon_krw`는 부가가치세법 제29조 제5항 제2호 환입 대상 판매자 귀속 매출 취소액이며, `naver_smartstore` 반품 시 플랫폼 쿠폰 정산 보전분 회수액까지 포함, VAT 포함).
3. **3-CTE `UNION ALL` 합산**:
   - 주문월 GMV CTE(`ordered_at`), 구매확정월 인식 매출 CTE(`confirmed_at`), 반품완료월 차감 CTE(`completed_date`)를 `(revenue_month, channel_id, category_l1)`로 각각 집계한 뒤 **`UNION ALL` 후 `GROUP BY`**로 `구매확정월 인식 매출 - 반품완료월 차감 매출`을 산출합니다[^1].
4. **Non-additive `distinct_customers` 규칙**:
   - `distinct_customers`는 구매확정월(`confirmed_at` KST) CTE에서만 산출하며 GMV·반품 CTE에서는 `NULL`입니다. 채널·카테고리 간 `SUM(distinct_customers)` 합산을 금지합니다.

[^1]: 주문일(`ordered_at`), 구매확정일(`confirmed_at`), 반품완료일(`completed_date`)의 귀속월이 서로 다를 수 있으므로 3-CTE `UNION ALL` 패턴이 필수입니다.
