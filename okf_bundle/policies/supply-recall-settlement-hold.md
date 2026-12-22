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
1. **결함 공유부품 영향 범위(Blast Radius)**: `COMP-BATT-L9` 등 공유부품을 탑재한 SKU에서 고심각도 불량 반품(`return_reason = 'defective'`, `claim_severity = 'high'`)이 급증하여 제조 OEM 또는 동일 지주사 계열 공급사의 품질 리스크가 확인된 경우 정산 보류 초안을 생성할 수 있습니다.
2. **단건 보류 상한 (Policy Cap)**: 단일 `SETTLEMENT_HOLD` 제안 금액(`hold_amount_krw`)은 최대 **50,000,000 KRW**를 초과할 수 없습니다. 상한 초과 시 시스템은 초안 생성 단계에서 즉시 거부(`ValueError`)합니다.
3. **증빙 추적 필수 (`evidence_query_id`)**: 모든 정산 보류 초안은 비어 있지 않은 `evidence_query_id`(BigQuery 잡 ID 또는 Spanner/로컬 그래프 실행 ID)를 반드시 첨부해야 합니다.

## 2. HITL 승인 권한 및 자율 실행 금지
1. **자율 실행 금지 (Zero Autonomous Execution)**: 에이전트는 어떠한 경우에도 공급사 정산 보류를 자율 실행하지 않으며, CQRS Write Plane에 `PENDING_APPROVAL` 상태의 초안만 기록합니다[^1].
2. **승인자 RBAC**: `SETTLEMENT_HOLD` 초안의 최종 승인 및 실행은 **`md-lead`** 또는 **`finance-controller`** 권한을 보유한 승인자만 수행할 수 있으며, 미인가 역할(예: `cs-lead`)의 승인 시도는 `PermissionError`로 차단됩니다.

[^1]: CQRS 분리 원칙에 따라 분석 읽기 경로(BigQuery/Spanner Graph)와 운영 쓰기 경로(`action_proposals`)는 격리되며, 승인 전에는 `execution_receipt`가 발급되지 않습니다.
