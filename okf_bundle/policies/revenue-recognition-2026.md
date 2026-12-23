---
title: "2026 회계연도 매출 인식 및 반품 차감 공식 정책"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-12-22T01:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-12-22T02:00:00Z"
  by: "human:finance-controller"
lob_scope: ["finance"]
tags: ["policy", "accounting", "vat", "stable"]
---

# 2026 회계연도 매출 인식 및 반품 차감 공식 정책

- 승인 주체: **재무총괄(Finance Controller)**
- 시행일: 2026-01-01 (`policies/revenue-recognition-2025.md` 대체)
- 적용 대상: `bigquery://<PROJECT_ID>/guoglestore_raw`, `bigquery://<PROJECT_ID>/guoglestore_mart`

## 1. 회계 기준 (세법 공급가액과 사내 관리회계 귀속 시점 분리)
- **부가가치세법 제29조 제3항·제5항·제30조 (공급가액 산출)**: 자사 부담 쿠폰(`item_company_coupon_krw`)은 제29조 제5항 제1호상 매출에누리이므로 VAT 포함가에서 선차감하고, 제29조 제3항·제30조(불분명 시 제29조 제7항 100/110)에 따라 `NUMERIC '1.1'`로 나눈 뒤 사내 원 단위 반올림(`ROUND_HALF_AWAY_FROM_ZERO`)으로 공급가액을 산출합니다. 2026년 8월 기준 사내 기준이 공급가액 직접 절사(`TRUNC(공급대가/1.1)`, 국고금 관리법 제47조 제2항) 대비 인식 매출 `+88 KRW`(순매출 `+77 KRW`) 높고, 한국 B2C 표준 역산(`공급대가 - TRUNC(공급대가/11)`) 대비 인식 매출 `-112 KRW`(순매출 `-107 KRW`) 낮습니다. 플랫폼 부담 쿠폰(`item_platform_coupon_krw`)은 사내 정책상 정산 보전액으로 미차감합니다(플랫폼 중개수수료 판례 대법원 2014두298과 별개로, 입점 판매자 기준 사전 약정 감액 여부를 검토합니다).
- **구오글스토어 사내 관리회계 및 부가세 수정 기준 (귀속 시점)**: GMV는 주문일(`ordered_at` KST), 수익 인식은 구매확정일(`raw_order_items.confirmed_at` KST), 반품 차감은 환불 완료일(`completed_date`) 월에 귀속합니다. 원천 주문·반품 금액 컬럼(`*_krw`)과 정가(`list_price_krw`)는 VAT 포함이며 `raw_products.cost_krw`만 VAT 별도 단위 매입원가 기준입니다. 법정 K-IFRS 1115 재무제표 결산 시에는 월말 배송완료·인도 기준 통제 이전 시점(문단 31·38) 컷오프 조정과 기말 반품충당부채(Refund Liability)·반품회수자산(Right-of-Return Asset, 단 결함 리콜 반품은 회수가치 `0원`·폐기 손실 처리)을 별도 추정·계상합니다.

1. **타임존 및 3개 귀속 축**: 모든 월별 집계는 `Asia/Seoul` (KST)을 적용합니다. GMV는 `DATE_TRUNC(DATE(o.ordered_at, 'Asia/Seoul'), MONTH)`, 인식 매출·구매확정 고객 수는 `DATE_TRUNC(DATE(i.confirmed_at, 'Asia/Seoul'), MONTH)`, 반품 차감은 `DATE_TRUNC(r.completed_date, MONTH)`로 귀속합니다.
2. **사내 QA 제외**: `raw_customers.is_internal_test = FALSE` 필터를 필수 적용합니다.
3. **PG 중복 제거**: `raw_orders`는 `QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY updated_at DESC, order_event_id DESC) = 1`로 중복 제거 후 `raw_order_items`와 조인합니다. (`raw_orders` 헤더 금액 컬럼은 부분취소 전 최초 주문 기준이므로 라인 집계 시 반드시 `raw_order_items`의 `item_status` 필터를 적용합니다.)
4. **GMV (VAT 포함, `ordered_at` KST 월)**: `order_status IN ('paid', 'confirmed') AND item_status != 'canceled'` 대상 `SUM(item_gross_krw)`.
5. **구매확정월 인식 매출 (공급가액, `confirmed_at` KST 월)**: `item_status IN ('confirmed', 'returned') AND confirmed_at IS NOT NULL` 대상 `CAST(ROUND(CAST((item_gross_krw - item_company_coupon_krw) AS NUMERIC) / NUMERIC '1.1', 0, 'ROUND_HALF_AWAY_FROM_ZERO') AS INT64)`. 자사 쿠폰(`item_company_coupon_krw`)만 매출에누리로 선차감하며, 플랫폼 쿠폰(`item_platform_coupon_krw`, `naver_smartstore` 전용)은 차감하지 않습니다.
6. **반품완료월 차감 매출 (공급가액, `completed_date` 월)**: `refund_status = 'completed'` 대상 `CAST(ROUND(CAST(refund_amount_krw AS NUMERIC) / NUMERIC '1.1', 0, 'ROUND_HALF_AWAY_FROM_ZERO') AS INT64)` (`refund_amount_krw = item_gross_krw - item_company_coupon_krw`는 부가가치세법 제29조 제5항 제2호 환입 대상 판매자 귀속 매출 취소 기준액이며, `naver_smartstore` 반품 시 플랫폼 쿠폰 정산 보전분 회수액까지 포함합니다. 실운영 OMS에서는 고객 현금 환불액 `customer_refund_krw`와 플랫폼 쿠폰 회수액 `platform_coupon_clawback_krw`를 분리 관리합니다. `completed_date`는 `completed`일 때만 non-null).
7. **월 순매출 합산 (3-CTE `UNION ALL`)**: 주문월 GMV CTE(`ordered_at`), 구매확정월 인식 매출 CTE(`confirmed_at`), 반품완료월 차감 CTE(`completed_date`)를 `(revenue_month, channel_id, category_l1)`로 각각 집계 후 **`UNION ALL` + `GROUP BY`**로 합산합니다[^1].
8. **Non-additive `distinct_customers`**: 마트의 `distinct_customers`는 구매확정월(`confirmed_at` KST) CTE에서만 산출(GMV·반품 CTE `NULL`)되므로, 채널·카테고리 간 `SUM(distinct_customers)` 합산을 금지합니다.

## 2. 공식 소문자 Enum 값 목록
- `channel_type`: `own_app`, `naver_smartstore`, `offline_store`
- `category_l1`: `electronics`, `living`, `beauty`
- `membership_tier`: `vip`, `gold`, `silver`
- `payment_method`: `tosspay`, `naverpay`, `kakaopay`, `card` (`offline_store`는 `naverpay` 불가)
- `order_status`: `paid`, `confirmed`, `canceled`
- `item_status`: `paid`, `confirmed`, `canceled`, `returned`
- `return_reason`: `defective`, `change_of_mind`, `shipping_delay` (`offline_store`는 `shipping_delay` 불가)
- `refund_status`: `completed`, `pending`, `rejected`
- `claim_severity`: `high`, `medium`, `low`
- `tier` (`raw_suppliers`): `holding`, `subsidiary`, `oem`

[^1]: `completed_date` 기준 반품완료월 차감은 2026년 재무총괄(Finance Controller) 확정 회계 원칙이며, 구 2025년 주문월 소급 차감 방식은 폐기되었습니다.
