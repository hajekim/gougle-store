---
title: "공급망 리콜·공유부품 결함 정산 보류(SETTLEMENT_HOLD) 운영 정책"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-21T09:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-09-21T10:00:00Z"
  by: "human:md-ops-lead"
lob_scope: ["ops_md_qa", "finance"]
tags: ["policy", "ops", "settlement_hold", "blast_radius", "hitl", "stable"]
---

# 공급망 리콜·공유부품 결함 정산 보류(`SETTLEMENT_HOLD`) 운영 정책

- 승인 주체: **MD 운영 리드(`human:md-ops-lead`)** 및 **재무총괄(`human:finance-controller`)**
- 적용 LoB: `ops_md_qa`, `finance`
- 근거 데이터셋: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_suppliers`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_products`, `bigquery://<PROJECT_ID>/guoglestore_raw/raw_returns_claims`

## 1. 발동 기준 (`SETTLEMENT_HOLD`)
1. **공유부품 Blast Radius 및 대상 법인 적격성**: `COMP-BATT-L9` 등 공유부품 탑재 SKU에서 고심각도 불량(`return_reason = 'defective'`, `claim_severity = 'high'`)이 급증해 OEM·계열 공급사 리스크가 확인되면 초안을 생성할 수 있습니다. 단, 직접 납품 SKU·미지급 정산잔액이 없는 순수 지주회사(`tier = 'holding'`, 예: `SUP-HOLD-01`)는 정산 보류 대상에서 제외합니다.
2. **단건 상한 (Policy Cap)**: 단일 `hold_amount_krw`는 전사 기준 **50,000,000 KRW** 초과 시 `ValueError`로 거부합니다(901건 합성 표본과 달리 실운영에서는 대상 법인의 확정 미지급 정산잔액 내로 추가 제한).
3. **증빙·법적 경계**: 비어 있지 않은 `evidence_query_id`가 필수이며, 형제 자회사(`SUP-SUB-02`, `SUP-OEM-03`)나 타 SKU 손해 상계 시 **법인격 독립 원칙**(사전 상계 특약 필수), **대규모유통업법 제7조·제8조·제17조**(상품대금 감액 금지·지급 기한[직매입 60일/특약·위수탁 40일]·불이익 제공 금지), PB 위탁제조 시 **하도급법 제11조·제13조**(부당 감액 금지·60일 지급 기한)를 최종 확인합니다.

## 2. HITL 승인 권한 및 자율 실행 금지
1. **자율 실행 금지 (Zero Autonomous Execution)**: 에이전트는 어떠한 경우에도 공급사 정산 보류를 자율 실행하지 않으며, CQRS Write Plane에 `PENDING_APPROVAL` 상태의 초안만 기록합니다[^1].
2. **승인자 RBAC 및 계열사 상계 에스컬레이션**: 직접 결함 OEM(`SUP-OEM-01`) 대상 `SETTLEMENT_HOLD` 초안의 최종 승인·실행은 **`md-lead`** 또는 **`finance-controller`** 권한 보유자가 수행합니다. 형제 자회사 등 타 법인 상계 플래그(`cross_entity_setoff_review_required: true`)가 첨부된 초안은 **`finance-controller`** 또는 **`legal-counsel`** 권한 보유자만 승인할 수 있으며(`md-lead` 단독 승인 불가), 미인가 역할(예: `cs-lead`)의 승인 시도는 `PermissionError`로 차단됩니다.

[^1]: CQRS 분리 원칙에 따라 분석 읽기 경로(BigQuery/Spanner Graph)와 운영 쓰기 경로(`action_proposals`)는 격리되며, 승인 전에는 `execution_receipt`가 발급되지 않습니다.
