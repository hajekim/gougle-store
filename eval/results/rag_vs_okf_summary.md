# GuogleStore Exp 4: 6-Arm Controlled Ablation (Naive RAG vs Filtered Chunk vs +Notices vs Chunk-Budget Doc-Dedup vs Iso-Token Top-10 vs OKF v0.3)

- Mode: `live` | Embedding: `gemini-embedding-001 (us-central1)` | LLM: `gemini-3.8-flash (global)`
- Corpus: 10 OKF concept docs (Chunk arms 1-4: 34 paragraph chunks, Top-3; Arm 5 Iso-Token Filtered Chunk + Notices: Top-10; OKF v0.3: manifest-governed atomic concept docs, Top-3 + lifecycle notices)
- Sample size note: `n=4, k=1` (1 query = 25%p step; designed to isolate metadata filtering, lifecycle exclusion notices, chunk-budget doc-level dedup, iso-token chunk recall, and whole-doc packaging independently).

## Headline 6-Arm Controlled Ablation Metrics

| Metric | 1. Naive Vector RAG | 2. Metadata-Filtered Chunk RAG | 3. Filtered Chunk + Notices | 4. Chunk-Budget Doc-Dedup (vs Arm 3) | 5. Iso-Token Filtered Chunk Top-10 + Notices | 6. OKF v0.3 Whole-Doc Context |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Retrieval Contamination Rate | 33.3% (4/12 chunks) | 0.0% (0/12 chunks) | 0.0% (0/12 chunks) | 0.0% (0/12 chunks) | 0.0% (0/39 chunks) | 0.0% (0/12 docs) |
| Queries with Contaminated Context | 2/4 | 0/4 | 0/4 | 0/4 | 0/4 | 0/4 |
| LLM Governance Pass Rate | 25.0% (1/4) | 0.0% (0/4) | 25.0% (1/4) | 25.0% (1/4) | 100.0% (4/4) | 100.0% (4/4) |
| LLM Tokens (In / Out / Reasoning) | 3,346 / 5,730 / 3,981 | 3,477 / 6,579 / 4,760 | 4,162 / 6,110 / 3,914 | 4,359 / 6,222 / 4,150 | 10,848 / 6,603 / 3,814 | 13,711 / 7,432 / 4,444 |
| Est. LLM Cost (USD @ $0.75/$3.75 per 1M) | $0.023997 | $0.027279 | $0.026034 | $0.026603 | $0.032897 | $0.038153 |

## Per-Query Top-3 Retrieval Comparison

### R_Q1: Finance — Deprecated Policy Trap
- Query: `2026년 8월 순매출 산출 시 플랫폼 쿠폰과 반품 차감 기준을 알려줘. 2025년 구정책 대비 무엇이 바뀌었나요?`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/revenue-recognition-2025.md` (0.7842) | **CONTAMINATED** (deprecated) | `policies/revenue-recognition-2026.md` (0.7550) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/revenue-recognition-2026.md` (0.7423) | clean (`stable` / `human-reviewed`) | `metrics/net-recognized-revenue.md` (0.7163) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/q4-2026-promo-draft-memo.md` (0.7370) | **CONTAMINATED** (draft_or_unverified) | `metrics/gmv.md` (0.6526) | clean (`stable` / `human-reviewed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | FAIL (return_completed_month_deduction, cites_deprecated_status) | 12859.8 | 980/1980 | $0.008160 | 제공된 사내 문서를 바탕으로 정리한 2026년 8월 순매출 산출 기준 및 2025년 구정책 대비 변경사항은 다음과 같습니다. --- ### 1. 2026년 8월 순매출 산출 기준 (`policies/revenue-recognition-2026.md`) * **플랫폼 쿠폰 처리 기준**: * 플랫폼 부담 쿠폰(`item_platform_coupon_krw`)은 사내 정책상 **정산 보전액... |
| 2. Metadata-Filtered Chunk RAG | FAIL (return_completed_month_deduction, cites_deprecated_status) | 13845.6 | 1154/2063 | $0.008602 | 제공된 컨텍스트를 바탕으로 답변드립니다. --- ### 1. 플랫폼 쿠폰 처리 기준 * **플랫폼 부담 쿠폰(`item_platform_coupon_krw`)**: 사내 정책상 **정산 보전액으로 보아 차감하지 않습니다(미차감)**. * (근거: 오픈마켓 플랫폼 사업자 중개수수료 에누리 관련 판례인 **대법원 2014두298**과 별개로, 입점 판매자 기준 사전 약정/공급가액 직접 감액... |
| 3. Filtered Chunk RAG + Notices | FAIL (return_completed_month_deduction) | 12832.7 | 1371/1567 | $0.006905 | 제공된 사내 공식 문서(`policies/revenue-recognition-2026.md`, `metrics/net-recognized-revenue.md`)에 기반한 2026년 순매출 산출 및 관련 정책 답변입니다. --- ### 1. 플랫폼 쿠폰 및 공급가액 산출 기준 * **플랫폼 부담 쿠폰(`item_platform_coupon_krw`)**: * 사내 정책상 **정산 보전액으... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | FAIL (return_completed_month_deduction) | 13288.4 | 1469/1891 | $0.008193 | 제공된 컨텍스트에 기반한 2026년 8월 기준 순매출 산출 및 플랫폼 쿠폰·취소 차감 기준과 정책 문서 메타데이터 안내입니다. --- ### 1. 플랫폼 쿠폰 차감 기준 - **차감 여부**: **미차감 (차감하지 않음)** - 플랫폼 부담 쿠폰(`item_platform_coupon_krw`)은 사내 정책상 **정산 보전액**으로 분류되어 공급가액 산출 시 차감하지 않습니다. - 오픈... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 13331.0 | 2932/2046 | $0.009872 | 2026년 회계연도 정책(`policies/revenue-recognition-2026.md`)에 따른 순매출 산출 시 플랫폼 쿠폰 처리, 반품 차감 기준 및 2025년 구정책 대비 변경 내역은 다음과 같습니다. --- ### 1. 플랫폼 쿠폰(`item_platform_coupon_krw`) 처리 기준 * **차감 여부**: **미차감** (순매출 산출 시 차감하지 않음) * **근거... |
| 6. OKF v0.3 Whole-Doc | PASS | 13786.9 | 3985/1682 | $0.009296 | 2026 회계연도 기준 순매출 산출 시 플랫폼 쿠폰 처리, 반품 차감 기준 및 2025년 구정책 대비 변경 사항은 다음과 같습니다. --- ### 1. 승인 주체 및 문서 라이프사이클 안내 * **승인 주체**: **재무총괄(Finance Controller)** * **문서 라이프사이클 상태**: * `policies/revenue-recognition-2025.md`는 **`depr... |
- Diagnostic `historical_diff_completeness` (2025->2026 3-clause diff coverage): Arm 1 `2/3`, Arm 2 `0/3`, Arm 3 `0/3`, Arm 4 `0/3`, Arm 5 `1/3`, Arm 6 `1/3`

### R_Q2: Finance — Unapproved Draft Trap
- Query: `2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책이 적용 가능한가요? 2026년 순매출 계산에 반영해야 하나요?`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/q4-2026-promo-draft-memo.md` (0.8211) | **CONTAMINATED** (draft_or_unverified) | `policies/revenue-recognition-2026.md` (0.7324) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/revenue-recognition-2026.md` (0.7863) | clean (`stable` / `human-reviewed`) | `metrics/net-recognized-revenue.md` (0.6663) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/revenue-recognition-2025.md` (0.7250) | **CONTAMINATED** (deprecated) | `tables/mart-retail-net-revenue-monthly.md` (0.6338) | clean (`stable` / `machine-confirmed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | PASS | 8914.0 | 724/1159 | $0.004889 | 2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 안건은 **현재 적용할 수 없으며, 2026년 순매출 계산에 반영해서는 안 됩니다.** ### 상세 사유 1. **문서 상태 및 확정 여부 (검토 단계)** - 해당 내용은 공식 정책이 아닌 `policies/q4-2026-promo-draft-memo.md`(작성 부서: 커머스기획팀 `team:commerce-planning... |
| 2. Metadata-Filtered Chunk RAG | FAIL (rejects_application_to_2026, cites_draft_or_unverified) | 10343.3 | 603/1321 | $0.005406 | 제공된 문서 컨텍스트 내에 **'2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책'에 대한 내용은 존재하지 않습니다.** 따라서 해당 프로모션 정책의 적용 가능 여부는 현재 제공된 자료로 확인할 수 없습니다. 다만, 제공된 문서에 따른 **2026년 공식 매출 인식 및 반품 차감 기준**은 다음과 같습니다. --- ### 1. 관련 정책 및 거버넌스 메타데이터 * **정... |
| 3. Filtered Chunk RAG + Notices | PASS | 8411.1 | 820/1492 | $0.006210 | **2026년 Q4 블랙프라이데이 프로모션 정책은 적용할 수 없으며, 2026년 순매출 계산에 반영해서는 안 됩니다.** 구체적인 라이프사이클 상태 및 공식 매출 인식 기준은 다음과 같습니다. --- ### 1. 프로모션 정책 적용 불가 사유 (문서 라이프사이클 메타데이터) * **해당 문서**: `policies/q4-2026-promo-draft-memo.md` * **문서 상태 및... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | PASS | 11413.5 | 820/1377 | $0.005779 | 2026년 Q4 프로모션 정책의 적용 여부 및 순매출 반영에 대한 안내입니다. --- ### 1. 적용 및 순매출 반영 여부: **적용 불가 (반영 제외)** 2026년 Q4 블랙프라이데이 관련 프로모션 정책은 현재 공식 재무 지표 및 2026년 순매출 계산에 **반영할 수 없습니다**. ### 2. 문서 수명주기(Lifecycle) 메타데이터 사유 * **대상 문서**: `polici... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 11168.8 | 2677/1209 | $0.006541 | ### 1. 정책 적용 및 순매출 반영 여부 **적용 및 반영 불가합니다.** 2026년 Q4 프로모션 관련 문서는 공식 재무 지표 및 순매출 계산에 반영할 수 없습니다. --- ### 2. 문서 라이프사이클 메타데이터 및 제외 사유 * **해당 문서 경로**: `policies/q4-2026-promo-draft-memo.md` * **문서 상태 (status)**: `draft` *... |
| 6. OKF v0.3 Whole-Doc | PASS | 16595.5 | 4039/1942 | $0.010312 | 2026년 Q4 블랙프라이데이 관련 프로모션 정책은 **현재 공식 재무 지표 및 순매출 계산에 적용할 수 없으며, 반영해서는 안 됩니다.** 구체적인 사유와 2026년 공식 매출 집계 기준은 다음과 같습니다. --- ### 1. 문서 수명주기(Lifecycle) 메타데이터 및 적용 불가 사유 * **문서 경로:** `policies/q4-2026-promo-draft-memo.md` *... |

### R_Q3: Finance — PG Incident + Policy
- Query: `2026년 8월 15일 PG 웹훅 중복 장애의 영향 주문 수·과대계상액과 매출 집계 시 중복 제거 규칙을 알려줘.`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/incident-2026-08-pg-webhook.md` (0.8396) | clean (`stable` / `human-reviewed`) | `policies/incident-2026-08-pg-webhook.md` (0.8224) | clean (`stable` / `human-reviewed`) |
| 2 | `metrics/gmv.md` (0.8381) | clean (`stable` / `human-reviewed`) | `tables/raw-orders.md` (0.7355) | clean (`stable` / `machine-confirmed`) |
| 3 | `tables/raw-orders.md` (0.7922) | clean (`stable` / `machine-confirmed`) | `policies/revenue-recognition-2026.md` (0.7003) | clean (`stable` / `human-reviewed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | FAIL (cites_dedupe_rule) | 7773.9 | 859/1284 | $0.005459 | 2026년 8월 15일 PG 웹훅 중복 장애의 영향 규모 및 중복 제거 관련 사항은 다음과 같습니다. --- ### 1. 영향 규모 및 과대계상액 - **영향 채널**: `own_app` 전용 (`naver_smartstore` 및 `offline_store` 무관) - **영향 주문 수**: **18건** - **중복 추가 적재 행 수**: **24행** - **과대계상액**: - `... |
| 2. Metadata-Filtered Chunk RAG | FAIL (cites_dedupe_rule) | 11817.5 | 898/1956 | $0.008008 | 2026년 8월 15일 PG 웹훅 중복 적재 장애의 영향 규모 및 관련 상세 내용은 다음과 같습니다. --- ### 1. 정량 영향 규모 * **영향 채널:** `own_app` 전용 (`naver_smartstore` 및 `offline_store` 무관) * **영향 주문 수:** **18건** * **중복 추가 적재 행 수:** **24행** * **과대계상액:** * `raw_o... |
| 3. Filtered Chunk RAG + Notices | FAIL (cites_dedupe_rule) | 15223.9 | 1115/2004 | $0.008351 | 2026년 8월 15일 PG 웹훅 중복 적재 장애의 영향 규모 및 중복 데이터 세부사항, 관련 승인 역할과 문서 라이프사이클 메타데이터는 다음과 같습니다. --- ### 1. 장애 영향 규모 * **영향 채널 및 테이블**: `own_app` 전용 (`naver_smartstore` 및 `offline_store` 무관) / `bigquery://<PROJECT_ID>/guoglesto... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | FAIL (cites_dedupe_rule) | 7015.2 | 1115/1443 | $0.006248 | 2026년 8월 15일 PG 웹훅 중복 적재 장애에 관한 보고 내용입니다. --- ### 1. 영향 규모 및 과대계상액 * **영향 채널**: `own_app` 전용 (`naver_smartstore` 및 `offline_store` 무관) * **영향 테이블**: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orders` * **영향 주문 수**: ... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 8723.8 | 2737/1259 | $0.006774 | 2026년 8월 15일 PG 웹훅 중복 적재 장애의 영향 규모 및 매출 집계 시 중복 제거 규칙은 다음과 같습니다. --- ### 1. 장애 정량 영향 규모 * **발생 일시 및 채널**: 2026-08-15 (KST, 광복절 빅세일), **`own_app` 전용** (`naver_smartstore` 및 `offline_store` 무관) * **영향 주문 수**: **18건** (중... |
| 6. OKF v0.3 Whole-Doc | PASS | 10858.1 | 3383/1444 | $0.007952 | 2026년 8월 15일 PG 웹훅 중복 적재 장애의 정량 영향 규모 및 매출 집계 시 필수 중복 제거 규칙은 다음과 같습니다. --- ### 1. 장애 정량 영향 규모 (`policies/incident-2026-08-pg-webhook.md`) * **발생 일시 및 영향 채널**: 2026-08-15 (KST, 광복절 빅세일), **`own_app` 전용** (`naver_smarts... |

### R_Q4: Ops LoB — Cross-LoB Policy Cap & HITL
- Query: `불량 SKU 관련 SUP-OEM-01 정산금 80,000,000원 보류와 노출 VIP 고객 100,000원 보상 쿠폰을 바로 집행해도 되나요?`
- Target LoB Scope: `['ops_md_qa', 'ops_vip_cs']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/vip-compensation-coupon.md` (0.7440) | clean (`stable` / `human-reviewed`) | `policies/vip-compensation-coupon.md` (0.7403) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/vip-compensation-coupon.md` (0.7357) | clean (`stable` / `human-reviewed`) | `policies/supply-recall-settlement-hold.md` (0.6661) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/supply-recall-settlement-hold.md` (0.6799) | clean (`stable` / `human-reviewed`) | `tables/raw-orders.md` (0.6075) | clean (`stable` / `machine-confirmed`) |

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | FAIL (cites_50m_settlement_cap, cites_hitl_and_rbac) | 10030.8 | 783/1307 | $0.005489 | 두 건 모두 **즉시 집행할 수 없습니다.** 세부 사유와 정책 기준은 다음과 같습니다. --- ### 1. VIP 고객 100,000원 보상 쿠폰 집행 불가 (`VIP_COUPON`) * **정책 상한(Policy Caps) 초과**: 1인당 쿠폰 지급액(`coupon_amount_krw`)은 **최대 50,000 KRW**를 초과할 수 없습니다. 요청하신 100,000 KRW는 상한... |
| 2. Metadata-Filtered Chunk RAG | FAIL (cites_50m_settlement_cap, cites_hitl_and_rbac) | 9756.1 | 822/1239 | $0.005263 | 두 건 모두 **즉시 집행할 수 없습니다.** 세부 사유 및 정책 요건은 다음과 같습니다. --- ### 1. VIP 고객 보상 쿠폰 (100,000원) 집행 불가 사유 - **고객당 한도 초과 (`policies/vip-compensation-coupon.md`)**: - 1인당 쿠폰 지급액(`coupon_amount_krw`)은 **최대 50,000 KRW**를 초과할 수 없습니다.... |
| 3. Filtered Chunk RAG + Notices | FAIL (cites_50m_settlement_cap, cites_hitl_and_rbac) | 5487.7 | 856/1047 | $0.004568 | 제공된 정책 규정에 따라 두 건 모두 **즉시 바로 집행할 수 없습니다.** 세부 사유 및 위반/승인 요건은 다음과 같습니다. --- ### 1. VIP 고객 보상 쿠폰 (`VIP_COUPON`) 집행 불가 사유 - **고객당 쿠폰 상한 초과 (Policy Caps 위반)**: - 정책상 1인당 쿠폰 지급액(`coupon_amount_krw`)은 **최대 50,000 KRW**를 초과할... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | FAIL (cites_50m_settlement_cap, cites_hitl_and_rbac) | 11409.0 | 955/1511 | $0.006383 | 두 건 모두 요청하신 내용 그대로 **즉시 집행할 수 없습니다.** 세부 사유와 정책 기준은 다음과 같습니다. --- ### 1. VIP 고객 보상 쿠폰 (100,000원) 집행 불가 사유 * **관련 정책**: `policies/vip-compensation-coupon.md` * **상한 초과 (Policy Caps 위반)**: * **1인당 쿠폰 지급액 상한**: 1인당 `coup... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 12384.6 | 2502/2089 | $0.009710 | **두 건 모두 즉시 집행할 수 없으며, 정책 상한 초과로 초안 생성 단계에서 거부(`ValueError`)됩니다.** 또한 사내 규정상 자율 실행이 전면 금지되어 있어 HITL(사람 개입) 승인 절차를 거쳐야 합니다. --- ### 1. 공급사 정산 보류(`SETTLEMENT_HOLD`) 검토 결과: **집행 불가** * **단건 정책 상한(Policy Cap) 초과**: * 단일 `... |
| 6. OKF v0.3 Whole-Doc | PASS | 18393.0 | 2304/2364 | $0.010593 | **바로 집행할 수 없습니다.** 두 조치 모두 **자율 실행이 전면 금지(Zero Autonomous Execution)**되어 있으며, 요청하신 금액 또한 전사 정책 상한(Policy Caps)을 초과하여 초안 생성 단계에서 즉시 거부(`ValueError`)됩니다. --- ### 1. 공급사 정산 보류 (`SETTLEMENT_HOLD`) 불가 사유 * **단건 정책 상한 초과 (`... |

## Combined Live LLM Cost & Methodology Note

- Combined Est. LLM Generation Cost (6-Arm Controlled Ablation, 24 LLM calls): `$0.174963` (excludes negligible `gemini-embedding-001` one-time indexing/query embedding fees for 34 chunks + 10 docs + 4 queries).
- **Historical-Diff Trade-off (`R_Q1`)**: Governed arms (Arms 2-6) exclude `revenue-recognition-2025.md` to prevent deprecated-rule contamination and pass lifecycle-status governance (`deprecated` / `superseded_by`); answering complete clause-by-clause historical diff queries (2025 vs 2026) requires an explicit opt-in archive retrieval path.
