---
title: "공급망 결함 노출 VIP 고객 선제 사과 쿠폰(VIP_COUPON) 운영 정책"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-21T09:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-09-21T10:00:00Z"
  by: "human:cs-ops-lead"
lob_scope: ["ops_vip_cs"]
tags: ["policy", "ops", "vip_coupon", "blast_radius", "hitl", "stable"]
---

# 공급망 결함 노출 VIP 고객 선제 사과 쿠폰(`VIP_COUPON`) 운영 정책

- 승인 주체: **CS 운영 리드(`human:cs-ops-lead`)**
- 적용 LoB: `ops_vip_cs`
- 근거 데이터셋: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orders`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_customers`

## 1. 발동 기준 (`VIP_COUPON`)
1. **대상 코호트**: 결함 공유부품(`COMP-BATT-L9` 등) Blast Radius에 노출된 형제 자회사 SKU의 미확정 결제 완료 주문(`order_status = 'paid'`, `item_status = 'paid'`)을 보유한 **VIP 고객(`membership_tier = 'vip'`, `is_internal_test = FALSE`)**을 대상으로 합니다.
2. **고객당 쿠폰 상한 및 건당 총예산 상한 (Policy Caps)**: 1인당 쿠폰 지급액(`coupon_amount_krw`)은 최대 **50,000 KRW**를 초과할 수 없으며, 1건의 제안에서 지급하는 전체 총예산(`coupon_amount_krw * len(customer_ids)`)도 최대 **5,000,000 KRW**(`VIP_COUPON_MAX_TOTAL_BUDGET_KRW`)를 초과할 수 없습니다. 두 상한 중 하나라도 초과하면 초안 생성 단계에서 즉시 거부(`ValueError`)합니다.
3. **증빙 추적 필수 (`evidence_query_id`)**: 모든 쿠폰 지급 초안은 비어 있지 않은 `evidence_query_id`를 반드시 포함해야 합니다.

## 2. HITL 승인 권한 및 자율 실행 금지
1. **자율 실행 금지 (Zero Autonomous Execution)**: 에이전트는 쿠폰을 자율 발급하지 않으며, 오직 `PENDING_APPROVAL` 상태의 승인 요청 초안만 생성합니다[^1].
2. **승인자 RBAC**: `VIP_COUPON` 초안의 최종 승인 및 실행은 **`cs-lead`** 권한을 보유한 승인자만 수행할 수 있으며, 타 부서 역할의 승인 시도는 `PermissionError`로 차단됩니다.

[^1]: VIP 쿠폰은 자사 부담 쿠폰(`item_company_coupon_krw`)으로 귀속될 수 있으므로, 재무 영향 통제를 위해 1인당 상한(50,000 KRW), 건당 총예산 상한(5,000,000 KRW), 그리고 `cs-lead` HITL 승인이 필수입니다.
