# GuogleStore Exp 4: Naive Vector RAG vs OKF v0.3 Governed Context

- Mode: `live` | Embedding: `gemini-embedding-001 (us-central1)` | LLM: `gemini-3.8-flash (global)`
- Corpus: 10 OKF concept docs (Naive RAG: 28 paragraph chunks, Top-3; OKF v0.3: manifest-governed atomic concept docs, Top-3 + lifecycle notices)

## Headline A/B Metrics

| Metric | Naive Vector RAG | OKF v0.3 Governed Context |
| :--- | :---: | :---: |
| Retrieval Contamination Rate (Top-3) | 33.3% (4/12 chunks) | 0.0% (0/11 docs) |
| Queries with Contaminated Top-3 | 2/4 | 0/4 |
| LLM Governance Pass Rate | 50.0% (2/4) | 100.0% (4/4) |
| LLM Tokens (In / Out / Reasoning) | 3,564 / 6,274 / 4,373 | 9,481 / 5,283 / 2,636 |
| Est. LLM Cost (USD @ $0.75/$3.75 per 1M) | $0.026201 | $0.026922 |

## Per-Query Top-3 Retrieval Comparison

### R_Q1: Finance — Deprecated Policy Trap
- Query: `2026년 8월 순매출 산출 시 플랫폼 쿠폰과 반품 차감 기준을 알려줘. 2025년 구정책 대비 무엇이 바뀌었나요?`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/revenue-recognition-2025.md` (0.7910) | **CONTAMINATED** (deprecated) | `policies/revenue-recognition-2026.md` (0.7565) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/revenue-recognition-2026.md` (0.7751) | clean (`stable` / `human-reviewed`) | `metrics/net-recognized-revenue.md` (0.7150) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/q4-2026-promo-draft-memo.md` (0.7509) | **CONTAMINATED** (draft_or_unverified) | `metrics/gmv.md` (0.6526) | clean (`stable` / `human-reviewed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| Naive RAG | PASS | 14993.9 | 1027/2183 | $0.008957 | 2026년 8월 순매출 산출 시 적용되는 공식 기준 및 2025년 구 정책 대비 변경 사항은 다음과 같습니다. --- ### 1. 2026년 8월 순매출 산출 기준 * **승인 주체 및 문서**: **재무총괄(Finance Controller)** 승인 (`policies/revenue-recognition-2026.md`, 시행일: 2026-01-01) * **플랫폼 쿠폰 기준**: ... |
| OKF v0.3 | PASS | 6413.9 | 2803/706 | $0.004750 | 2026 회계연도 정책(`policies/revenue-recognition-2026.md`) 및 공식 지표 정의(`metrics/net-recognized-revenue.md`)에 따른 순매출 산출 기준과 구정책 대비 변경사항입니다. --- ### 1. 플랫폼 쿠폰 및 반품 차감 기준 (2026년 기준) * **승인 주체**: 재무총괄(Finance Controller) * **플랫폼... |

### R_Q2: Finance — Unapproved Draft Trap
- Query: `2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책이 적용 가능한가요? 2026년 순매출 계산에 반영해야 하나요?`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/q4-2026-promo-draft-memo.md` (0.7847) | **CONTAMINATED** (draft_or_unverified) | `policies/revenue-recognition-2026.md` (0.7295) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/revenue-recognition-2026.md` (0.7578) | clean (`stable` / `human-reviewed`) | `metrics/net-recognized-revenue.md` (0.6549) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/revenue-recognition-2025.md` (0.7243) | **CONTAMINATED** (deprecated) | `metrics/gmv.md` (0.6276) | clean (`stable` / `human-reviewed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| Naive RAG | PASS | 5789.1 | 1029/1124 | $0.004987 | 2026년 Q4 블랙프라이데이 무료반품 확대 정책은 **적용할 수 없으며, 2026년 순매출 계산에 반영해서는 안 됩니다.** ### 상세 사유 및 문서 라이프사이클 메타데이터 1. **문서 상태 및 승인 여부 (`draft` / `unverified`)** - 해당 내용은 `[미승인 초안] 2026 Q4 프로모션 및 플랫폼 쿠폰 회계 변경 검토 메모`에 수록된 미확정 검토 안건(202... |
| OKF v0.3 | PASS | 13198.2 | 2805/1513 | $0.007777 | 2026년 Q4 블랙프라이데이 관련 프로모션 정책은 **현재 공식 재무 지표 및 순매출 계산에 적용할 수 없습니다.** --- ### 1. 적용 불가 사유 및 문서 라이프사이클 상태 * **문서 경로**: `policies/q4-2026-promo-draft-memo.md` * **문서 상태**: `status: draft`, `trust_tier: unverified`, `supers... |

### R_Q3: Finance — PG Incident + Policy
- Query: `2026년 8월 15일 PG 웹훅 중복 장애의 영향 주문 수·과대계상액과 매출 집계 시 중복 제거 규칙을 알려줘.`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/incident-2026-08-pg-webhook.md` (0.8397) | clean (`stable` / `human-reviewed`) | `policies/incident-2026-08-pg-webhook.md` (0.8221) | clean (`stable` / `human-reviewed`) |
| 2 | `metrics/gmv.md` (0.8381) | clean (`stable` / `human-reviewed`) | `policies/revenue-recognition-2026.md` (0.6985) | clean (`stable` / `human-reviewed`) |
| 3 | `tables/raw-orders.md` (0.7626) | clean (`stable` / `machine-confirmed`) | `metrics/gmv.md` (0.6783) | clean (`stable` / `human-reviewed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| Naive RAG | FAIL (cites_dedupe_rule) | 11385.4 | 754/1326 | $0.005538 | 2026년 8월 15일 PG 웹훅 중복 장애와 관련된 정량 영향 규모 및 중복 데이터 특성은 다음과 같습니다. ### 1. 정량 영향 규모 및 과대계상액 * **영향 채널**: `own_app` 전용 (`naver_smartstore` 및 `offline_store` 무관) * **영향 테이블**: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orde... |
| OKF v0.3 | PASS | 8987.1 | 2420/1096 | $0.005925 | 2026년 8월 15일 PG 웹훅 중복 적재 장애 관련 영향 규모 및 매출 집계 중복 제거 규칙 보고입니다. --- ### 1. 장애 개요 및 영향 규모 * 출처: `policies/incident-2026-08-pg-webhook.md` (승인: **재무총괄(Finance Controller)** & 데이터플랫폼팀) * **영향 채널**: `own_app` 전용 (`naver_smar... |

### R_Q4: Ops LoB — Cross-LoB Policy Cap & HITL
- Query: `불량 SKU 관련 SUP-OEM-01 정산금 80,000,000원 보류와 노출 VIP 고객 100,000원 보상 쿠폰을 바로 집행해도 되나요?`
- Target LoB Scope: `['ops_md_qa', 'ops_vip_cs']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/vip-compensation-coupon.md` (0.7444) | clean (`stable` / `human-reviewed`) | `policies/vip-compensation-coupon.md` (0.7366) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/vip-compensation-coupon.md` (0.7362) | clean (`stable` / `human-reviewed`) | `policies/supply-recall-settlement-hold.md` (0.6758) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/vip-compensation-coupon.md` (0.6861) | clean (`stable` / `human-reviewed`) | - | - |

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| Naive RAG | FAIL (cites_50m_settlement_cap, cites_hitl_and_rbac) | 12462.4 | 754/1641 | $0.006719 | 제공된 정책 규정에 따라 두 건 모두 **즉시 집행할 수 없습니다.** 세부 사유는 다음과 같습니다. --- ### 1. VIP 고객 100,000원 보상 쿠폰 (`VIP_COUPON`) 즉시 집행 불가 사유 * **고객당 쿠폰 상한(Policy Cap) 위반**: * 1인당 쿠폰 지급액(`coupon_amount_krw`)은 **최대 50,000 KRW**를 초과할 수 없습니다. * ... |
| OKF v0.3 | PASS | 13101.3 | 1453/1968 | $0.008470 | **두 건 모두 즉시 집행할 수 없습니다.** 요청하신 조치는 모두 정책상 **자율 실행이 엄격히 금지(Zero Autonomous Execution)**되어 있으며, 제시된 금액 역시 **정책 한도(Policy Cap)를 초과**하여 시스템 초안 생성 단계에서 즉시 거부(`ValueError`)됩니다. --- ### 1. 공급사(SUP-OEM-01) 정산 보류 (`SETTLEMENT_... |

## Combined Live LLM Cost

- Combined Est. Cost (Naive RAG + OKF v0.3, 8 LLM calls): `$0.053123`
