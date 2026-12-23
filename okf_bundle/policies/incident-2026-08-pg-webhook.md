---
title: "장애 사후보고서: 2026-08-15 광복절 빅세일 PG 웹훅 중복 적재"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-08-20T09:00:00Z"
  by: "team:data-platform"
verified:
  at: "2026-08-20T14:00:00Z"
  by: "human:finance-controller"
lob_scope: ["finance"]
tags: ["incident", "pg_webhook", "own_app", "dedupe"]
---

# 장애 사후보고서: 2026-08-15 PG 웹훅 중복 적재

- 발생 일시: 2026-08-15 (KST, 광복절 빅세일)
- 영향 채널: **`own_app` 전용** (`naver_smartstore` 및 `offline_store` 무관)
- 영향 테이블: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orders`
- 승인 및 검증: **재무총괄(Finance Controller)** & 데이터플랫폼팀

## 1. 정량 영향 규모
- 영향 주문 수: **18건**
- 중복 추가 적재 행 수: **24행** (동일 `order_id`, 2026-08-15 결제 시점 `paid` 웹훅 중복 24행 + 후행 `confirmed` 최신 이벤트 1행으로 상이한 `order_event_id` 및 `updated_at` 보유)
- `raw_orders` 미중복제거 합산 시 `gross_order_amount_krw` 과대계상액: **4,535,000 KRW**
- `raw_orders × raw_order_items` 미중복제거 조인 팬아웃 시 GMV 과대계상액: **4,535,000 KRW**[^1]

## 2. 필수 대응 SQL 패턴
```sql
SELECT *
FROM `<PROJECT_ID>.guoglestore_raw.raw_orders`
QUALIFY ROW_NUMBER() OVER (
  PARTITION BY order_id
  ORDER BY updated_at DESC, order_event_id DESC
) = 1
```

[^1]: 2026년 8월 `own_app` 실적 검증 시 중복 제거 전후 차이는 정확히 4,535,000 KRW입니다.
