---
title: "2026 회계연도 매출 인식 및 반품 차감 공식 정책"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T09:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-09-20T10:00:00Z"
  by: "human:finance-controller"
lob_scope: ["finance"]
tags: ["policy", "accounting", "vat", "stable"]
---

# 2026 회계연도 매출 인식 및 반품 차감 공식 정책

- 승인 주체: **재무총괄(Finance Controller)**
- 시행일: 2026-01-01 (`policies/revenue-recognition-2025.md` 대체)
- 적용 대상: `bigquery://<PROJECT_ID>/guoglestore_raw`, `bigquery://<PROJECT_ID>/guoglestore_mart`

## 1. 회계 기준 (세법 공급가액과 사내 인식 시점 분리)
- **부가가치세법 제29조 제5항 (공급가액 산출)**: 자사 부담 쿠폰(`item_company_coupon_krw`)은 매출에누리이므로 VAT 포함가에서 선차감한 뒤 `1.1`로 나누어 공급가액을 산출합니다. 플랫폼 부담 쿠폰(`item_platform_coupon_krw`)은 차감하지 않습니다.
- **구오글스토어 사내 회계 정책 (K-IFRS 1115 가정, 인식 시점)**: 결제 완료(`paid`)가 아닌 구매확정(`confirmed`) 시점에 수익을 인식하고, 환불 완료(`completed`) 시점에 반품완료월에서 차감합니다.

1. **타임존**: 모든 월별 집계는 `Asia/Seoul` (KST) 기준 `DATE_TRUNC(DATE(ordered_at, 'Asia/Seoul'), MONTH)`를 적용합니다.
2. **사내 QA 제외**: `raw_customers.is_internal_test = FALSE` 필터를 필수 적용합니다.
3. **PG 중복 제거**: `raw_orders`는 `QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY updated_at DESC, order_event_id DESC) = 1`로 중복 제거 후 `raw_order_items`와 조인합니다.
4. **GMV (VAT 포함)**: `order_status IN ('paid', 'confirmed') AND item_status != 'canceled'` 대상 `SUM(item_gross_krw)`.
5. **주문월 인식 매출 (공급가액)**: `item_status IN ('confirmed', 'returned')` 대상 `ROUND((item_gross_krw - item_company_coupon_krw) / 1.1)`. 자사 쿠폰(`item_company_coupon_krw`)만 매출에누리로 선차감하며, 플랫폼 쿠폰(`item_platform_coupon_krw`, `naver_smartstore` 전용)은 차감하지 않습니다.
6. **반품완료월 차감 매출 (공급가액)**: `refund_status = 'completed'` 대상 `ROUND(refund_amount_krw / 1.1)` (`completed_date` 월 귀속; `completed_date`는 `completed`일 때만 non-null).
7. **월 순매출 합산**: 주문월 인식 매출 CTE와 반품완료월 차감 CTE를 `(revenue_month, channel_id, category_l1)`로 각각 집계 후 **`UNION ALL` + `GROUP BY`**로 합산합니다[^1].
8. **Non-additive `distinct_customers`**: 마트의 `distinct_customers`는 주문월 구매확정 고객 CTE에서만 산출(반품 CTE `NULL`)되므로, 채널·카테고리 간 `SUM(distinct_customers)` 합산을 금지합니다.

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
