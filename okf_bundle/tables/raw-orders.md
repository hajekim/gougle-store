---
title: "raw_orders 운영 가이드 및 PG 중복 제거 계약"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T09:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-09-20T10:00:00Z"
  by: "process:dbt-ci"
lob_scope: ["finance", "ops_md_qa"]
tags: ["table", "raw", "dedupe", "fanout"]
---

# `guoglestore_raw.raw_orders`

- BigQuery URI: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orders`
- 하위 라인아이템 URI: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_order_items`
- 그레인(Grain): 1 row per PG webhook event (`order_event_id`). 정규 주문 키는 `order_id`.

## 필수 중복 제거 및 팬아웃 방지 계약
1. **PG 웹훅 중복 제거**: `raw_orders`를 직접 집계하거나 `raw_order_items`와 조인하기 전에 반드시 아래 `QUALIFY` 절로 `order_id`당 최신 1행만 추출해야 합니다[^1].
   ```sql
   SELECT *
   FROM `<PROJECT_ID>.guoglestore_raw.raw_orders`
   QUALIFY ROW_NUMBER() OVER (
     PARTITION BY order_id
     ORDER BY updated_at DESC, order_event_id DESC
   ) = 1
   ```
2. **헤더-아이템 안분 불변식 (부분취소 전 최초 주문 기준)**: `gross_order_amount_krw`, `company_coupon_krw`, `platform_coupon_krw`는 부분취소 전 최초 주문 시점의 헤더 총액으로 `raw_order_items` 전체 합계와 100% 일치하며, `customer_paid_krw = gross_order_amount_krw - company_coupon_krw - platform_coupon_krw`입니다. 부분취소(`item_status = 'canceled'`)가 발생한 온라인 주문의 유효 GMV·순매출 집계 시에는 반드시 `raw_order_items`에서 `item_status` 필터를 적용해야 합니다.
3. **채널 도메인 불변식**:
   - `platform_coupon_krw > 0`은 `naver_smartstore` 채널에서만 발생합니다.
   - `offline_store` (`offline_gangnam`, `offline_seongsu`, `offline_pangyo`, `offline_centum`)는 매장 영업시간(10:00∼21:59 KST)에만 거래가 발생하며, POS 현장 인도 즉시 구매확정(`confirmed_at = ordered_at`, `paid`·부분취소 불가)되고 `payment_method = 'naverpay'` 및 `return_reason = 'shipping_delay'`가 발생하지 않습니다.
   - `own_app` 채널에서만 2026-08-15 PG 웹훅 중복이 발생했습니다.

[^1]: 2026-08-15 광복절 빅세일 장애로 `own_app` 18건 주문에 24행의 중복 웹훅이 적재되었으며, 미제거 시 주문 총액 및 팬아웃 GMV가 4,535,000 KRW 과대계상됩니다.
