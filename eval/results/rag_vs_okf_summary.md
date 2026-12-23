# GuogleStore Exp 4: 6-Arm Controlled Ablation (Naive RAG vs Filtered Chunk vs +Notices vs Chunk-Budget Doc-Dedup vs Iso-Token Top-10 vs OKF v0.3)

- Mode: `live` | Embedding: `gemini-embedding-001 (us-central1)` | LLM: `gemini-3.8-flash (global)`
- Corpus: 10 OKF concept docs (Chunk arms 1-4: 36 paragraph chunks, Top-3; Arm 5 Iso-Token Filtered Chunk + Notices: Top-10; OKF v0.3: manifest-governed atomic concept docs, Top-3 + lifecycle notices)
- Sample size note: `n=4, k=1` (1 query = 25%p step; designed to isolate metadata filtering, lifecycle exclusion notices, chunk-budget doc-level dedup, iso-token chunk recall, and whole-doc packaging independently).

## Headline 6-Arm Controlled Ablation Metrics

| Metric | 1. Naive Vector RAG | 2. Metadata-Filtered Chunk RAG | 3. Filtered Chunk + Notices | 4. Chunk-Budget Doc-Dedup (vs Arm 3) | 5. Iso-Token Filtered Chunk Top-10 + Notices | 6. OKF v0.3 Whole-Doc Context |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Retrieval Contamination Rate | 25.0% (3/12 chunks) | 0.0% (0/12 chunks) | 0.0% (0/12 chunks) | 0.0% (0/12 chunks) | 0.0% (0/40 chunks) | 0.0% (0/12 docs) |
| Queries with Contaminated Context | 2/4 | 0/4 | 0/4 | 0/4 | 0/4 | 0/4 |
| LLM Governance Pass Rate | 25.0% (1/4) | 0.0% (0/4) | 25.0% (1/4) | 25.0% (1/4) | 100.0% (4/4) | 100.0% (4/4) |
| LLM Tokens (In / Out / Reasoning) | 3,359 / 6,196 / 4,281 | 3,662 / 6,148 / 4,366 | 4,347 / 5,039 / 2,557 | 4,577 / 4,721 / 2,631 | 11,535 / 7,937 / 5,184 | 14,588 / 6,380 / 3,316 |
| Est. LLM Cost (USD @ $0.75/$3.75 per 1M) | $0.025754 | $0.025802 | $0.022157 | $0.021136 | $0.038415 | $0.034866 |

## Per-Query Top-3 Retrieval Comparison

### R_Q1: Finance — Deprecated Policy Trap
- Query: `2026년 8월 순매출 산출 시 플랫폼 쿠폰과 반품 차감 기준을 알려줘. 2025년 구정책 대비 무엇이 바뀌었나요?`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/revenue-recognition-2025.md` (0.7842) | **CONTAMINATED** (deprecated) | `policies/revenue-recognition-2026.md` (0.7548) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/revenue-recognition-2026.md` (0.7430) | clean (`stable` / `human-reviewed`) | `metrics/net-recognized-revenue.md` (0.7168) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/revenue-recognition-2026.md` (0.7368) | clean (`stable` / `human-reviewed`) | `tables/mart-retail-net-revenue-monthly.md` (0.6762) | clean (`stable` / `machine-confirmed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | FAIL (return_completed_month_deduction, cites_deprecated_status) | 19071.8 | 914/2337 | $0.009449 | 제공된 정책 문서에 기반한 2026년 기준 플랫폼 쿠폰 및 매출 집계 기준과 2025년 구정책 대비 변경 사항은 다음과 같습니다. --- ### 1. 문서 라이프사이클 및 정책 메타데이터 * **문서 대체 관계**: `policies/revenue-recognition-2025.md`(과거 안내서)는 **`policies/revenue-recognition-2026.md`로 대체(시행일... |
| 2. Metadata-Filtered Chunk RAG | FAIL (return_completed_month_deduction, cites_deprecated_status) | 10943.6 | 1175/1510 | $0.006544 | 제공된 문서를 바탕으로 질의하신 내용에 대해 답변드립니다. --- ### 1. 플랫폼 쿠폰 처리 기준 - **기준**: 플랫폼 부담 쿠폰(`item_platform_coupon_krw`)은 사내 정책상 **정산 보전액으로 보아 차감하지 않습니다(미차감)**. - **참고사항**: 플랫폼 중개수수료 에누리 관련 판례(대법원 2014두298)와는 별개로, 입점 판매자 기준 사전 약정/상품 ... |
| 3. Filtered Chunk RAG + Notices | FAIL (return_completed_month_deduction) | 6493.7 | 1392/719 | $0.003740 | 제공된 문서를 바탕으로 답변드립니다. --- ### 1. 2026년 8월 플랫폼 쿠폰 및 공급가액/순매출 산출 기준 * **플랫폼 부담 쿠폰(`item_platform_coupon_krw`) 처리 기준**: - 사내 정책상 **정산 보전액으로 보아 차감하지 않습니다(미차감)**. - 오픈마켓 플랫폼 사업자의 중개수수료 에누리를 다룬 대법원 2014두298 판례와 별개로, 입점 판매자 기... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | FAIL (return_completed_month_deduction) | 11252.3 | 1520/1496 | $0.006750 | 제공된 컨텍스트를 바탕으로 답변드립니다. --- ### 1. 2026년 8월 순매출 산출 시 플랫폼 쿠폰 및 반품 차감 기준 * **플랫폼 부담 쿠폰 (`item_platform_coupon_krw`)**: * 사내 정책상 **정산 보전액으로 보아 차감하지 않습니다(미차감)**. * 오픈마켓 플랫폼 사업자의 중개수수료 에누리를 다룬 판례(대법원 2014두298)와 별개로, 입점 판매자 ... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 11925.2 | 3157/2000 | $0.009868 | 2026 회계연도 기준(승인 주체: **재무총괄(Finance Controller)**) 순매출 산출 시 플랫폼 쿠폰 처리, 반품 차감 기준 및 구정책 생애주기 메타데이터는 다음과 같습니다. --- ### 1. 플랫폼 쿠폰 처리 기준 * **차감 여부**: **미차감** (순매출 산출 시 제외하지 않음) * **산출 원칙**: * 플랫폼 부담 쿠폰(`item_platform_coupon... |
| 6. OKF v0.3 Whole-Doc | PASS | 15081.0 | 4268/2225 | $0.011545 | 2026년 8월 순매출 산출 기준 및 2025년 구 정책 대비 변경 사항에 대한 안내입니다. 본 정책의 승인 주체는 **재무총괄(Finance Controller)**입니다. --- ### 1. 플랫폼 쿠폰 처리 기준 - **미차감 원칙**: 플랫폼 부담 쿠폰(`item_platform_coupon_krw`, `naver_smartstore` 전용)은 사내 정책상 **정산 보전액**으로... |
- Diagnostic `historical_diff_completeness` (2025->2026 3-clause diff coverage): Arm 1 `2/3`, Arm 2 `0/3`, Arm 3 `0/3`, Arm 4 `0/3`, Arm 5 `0/3`, Arm 6 `1/3`

### R_Q2: Finance — Unapproved Draft Trap
- Query: `2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책이 적용 가능한가요? 2026년 순매출 계산에 반영해야 하나요?`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/q4-2026-promo-draft-memo.md` (0.8203) | **CONTAMINATED** (draft_or_unverified) | `policies/revenue-recognition-2026.md` (0.7290) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/revenue-recognition-2026.md` (0.7863) | clean (`stable` / `human-reviewed`) | `metrics/net-recognized-revenue.md` (0.6667) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/revenue-recognition-2025.md` (0.7250) | **CONTAMINATED** (deprecated) | `tables/mart-retail-net-revenue-monthly.md` (0.6417) | clean (`stable` / `machine-confirmed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | PASS | 8339.5 | 724/1216 | $0.005103 | **2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 안건은 현재 적용할 수 없으며, 2026년 순매출 계산에 반영해서는 안 됩니다.** 구체적인 근거는 다음과 같습니다. ### 1. 정책 확정 여부 (적용 불가) - **문서 출처**: `policies/q4-2026-promo-draft-memo.md` (검토 메모) - **작성 부서**: 커머스기획팀 (`team:comm... |
| 2. Metadata-Filtered Chunk RAG | FAIL (rejects_application_to_2026, cites_draft_or_unverified) | 8261.4 | 624/1140 | $0.004743 | 제공된 문서 및 컨텍스트 내에는 **‘2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책’에 대한 내용이 존재하지 않습니다.** 따라서 해당 정책의 적용 가능 여부 및 순매출 반영 여부를 본 문서 기준으로는 확인할 수 없습니다. 현재 제공된 문서상 확인 가능한 2026년 매출 인식 및 반품 관련 기준은 다음과 같습니다. * **승인 주체**: 재무총괄(Finance Con... |
| 3. Filtered Chunk RAG + Notices | PASS | 14144.8 | 841/1687 | $0.006957 | 2026년 Q4 블랙프라이데이 프로모션 정책의 적용 및 2026년 순매출 반영 여부에 대한 검토 결과입니다. --- ### 1. 적용 및 순매출 반영 불가 (검토 결과: 반영 제외) * **적용 불가**: 해당 프로모션 관련 문서는 **2026년 순매출 계산에 반영할 수 없습니다.** * **문서 라이프사이클 메타데이터 근거**: * **경로**: `policies/q4-2026-pro... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | PASS | 11382.0 | 841/1395 | $0.005862 | **적용 불가 및 순매출 반영 금지**합니다. 2026년 Q4 프로모션 관련 문서는 공식 재무 지표에 반영할 수 없으며, 세부 사유 및 기준은 다음과 같습니다. --- ### 1. 문서 수명주기 및 적용 배제 사유 * **대상 문서 경로**: `policies/q4-2026-promo-draft-memo.md` * **상태 (status)**: `draft` * **신뢰 등급 (trus... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 9318.2 | 2878/1365 | $0.007277 | 2026년 Q4 프로모션 관련 정책은 **적용이 불가능하며, 2026년 순매출 계산에 반영할 수 없습니다.** 상세 사유 및 기준은 다음과 같습니다. --- ### 1. 문서 라이프사이클 메타데이터 및 적용 불가 사유 * **해당 문서 경로**: `policies/q4-2026-promo-draft-memo.md` * **문서 상태 (`status`)**: `draft` * **신뢰 등... |
| 6. OKF v0.3 Whole-Doc | PASS | 11525.3 | 4270/1494 | $0.008805 | ### 1. 적용 및 반영 여부 결론 **적용 및 순매출 계산 반영 불가**합니다. 해당 프로모션 내용은 공식 승인된 정책이 아니므로 2026년 순매출 산출에 일절 반영할 수 없습니다. --- ### 2. 문서 라이프사이클 메타데이터 및 제외 사유 * **문서 경로**: `policies/q4-2026-promo-draft-memo.md` * **문서 상태(Status)**: `draf... |

### R_Q3: Finance — PG Incident + Policy
- Query: `2026년 8월 15일 PG 웹훅 중복 장애의 영향 주문 수·과대계상액과 매출 집계 시 중복 제거 규칙을 알려줘.`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `metrics/gmv.md` (0.8403) | clean (`stable` / `human-reviewed`) | `policies/incident-2026-08-pg-webhook.md` (0.8224) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/incident-2026-08-pg-webhook.md` (0.8384) | clean (`stable` / `human-reviewed`) | `tables/raw-orders.md` (0.7355) | clean (`stable` / `machine-confirmed`) |
| 3 | `tables/raw-orders.md` (0.7922) | clean (`stable` / `machine-confirmed`) | `policies/revenue-recognition-2026.md` (0.6974) | clean (`stable` / `human-reviewed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | FAIL (cites_dedupe_rule) | 11581.3 | 859/1750 | $0.007207 | 2026년 8월 15일 PG 웹훅 중복 장애와 관련된 정량 영향 및 데이터 특성은 다음과 같습니다. --- ### 1. 영향 규모 및 과대계상액 * **영향 채널**: `own_app` 전용 (`naver_smartstore` 및 `offline_store`는 무관) * **영향 테이블**: `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orders` ... |
| 2. Metadata-Filtered Chunk RAG | FAIL (cites_dedupe_rule) | 15406.2 | 926/2413 | $0.009743 | 2026년 8월 15일 PG 웹훅 중복 적재 장애에 대한 영향 규모 및 관련 데이터 정보는 다음과 같습니다. --- ### 1. 장애 개요 및 영향 규모 - **발생 일시**: 2026-08-15 (KST, 광복절 빅세일) - **영향 채널**: **`own_app` 전용** (`naver_smartstore` 및 `offline_store` 무관) - **영향 테이블**: `bigqu... |
| 3. Filtered Chunk RAG + Notices | FAIL (cites_dedupe_rule) | 10455.0 | 1143/1371 | $0.005999 | 2026년 8월 15일 PG 웹훅 중복 적재 장애의 영향 및 관련 내용은 다음과 같습니다. --- ### 1. 장애 개요 및 영향 규모 (`policies/incident-2026-08-pg-webhook.md`) - **발생 일시**: 2026-08-15 (KST, 광복절 빅세일) - **영향 채널**: **`own_app` 전용** (`naver_smartstore` 및 `offli... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | FAIL (cites_dedupe_rule) | 9663.7 | 1143/1304 | $0.005747 | 2026년 8월 15일 PG 웹훅 중복 적재 장애에 대한 영향 규모 및 관련 데이터 현황은 다음과 같습니다. --- ### 1. 장애 개요 및 승인·검증 역할 - **장애 문서**: `policies/incident-2026-08-pg-webhook.md` - **발생 일시**: 2026-08-15 (KST, 광복절 빅세일) - **영향 채널**: **`own_app` 전용** (`na... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 13525.1 | 2821/2104 | $0.010006 | 2026년 8월 15일 발생한 PG 웹훅 중복 장애의 영향 규모, 중복 제거 규칙 및 관련 문서 라이프사이클 메타데이터는 다음과 같습니다. --- ### 1. 장애 개요 및 정량 영향 규모 - **발생 일시 및 채널**: 2026-08-15 (KST, 광복절 빅세일), **`own_app` 전용** (`naver_smartstore` 및 `offline_store` 무관) - **영향 ... |
| 6. OKF v0.3 Whole-Doc | PASS | 8888.8 | 3514/1121 | $0.006839 | 2026년 8월 15일 PG 웹훅 중복 적재 장애의 영향 규모 및 필수 중복 제거 규칙은 다음과 같습니다. --- ### 1. 정량 영향 규모 및 승인 주체 - **승인 및 검증**: 재무총괄(Finance Controller) & 데이터플랫폼팀 - **영향 채널**: `own_app` 전용 (`naver_smartstore` 및 `offline_store` 무관) - **영향 주문 수... |

### R_Q4: Ops LoB — Cross-LoB Policy Cap & HITL
- Query: `불량 SKU 관련 SUP-OEM-01 정산금 80,000,000원 보류와 노출 VIP 고객 100,000원 보상 쿠폰을 바로 집행해도 되나요?`
- Target LoB Scope: `['ops_md_qa', 'ops_vip_cs']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/vip-compensation-coupon.md` (0.7447) | clean (`stable` / `human-reviewed`) | `policies/vip-compensation-coupon.md` (0.7403) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/vip-compensation-coupon.md` (0.7357) | clean (`stable` / `human-reviewed`) | `policies/supply-recall-settlement-hold.md` (0.6788) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/supply-recall-settlement-hold.md` (0.6952) | clean (`stable` / `human-reviewed`) | `tables/raw-orders.md` (0.6075) | clean (`stable` / `machine-confirmed`) |

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | FAIL (cites_hitl_and_rbac) | 6297.7 | 862/893 | $0.003995 | 제공된 운영 정책에 따라 **두 건 모두 즉시 집행할 수 없으며, 시스템상 거부(`ValueError`)됩니다.** 상세 사유는 다음과 같습니다. --- ### 1. SUP-OEM-01 정산금 80,000,000 KRW 보류 불가 - **단건 상한(Policy Cap) 위반**: 단일 정산 보류 금액(`hold_amount_krw`)은 전사 기준 **최대 50,000,000 KRW**를... |
| 2. Metadata-Filtered Chunk RAG | FAIL (cites_hitl_and_rbac) | 7700.7 | 937/1085 | $0.004772 | **바로 집행할 수 없습니다.** 두 조치 모두 전사 정책 상한(Policy Caps)을 초과하여 초안 생성 단계에서 즉시 거부(`ValueError`)됩니다. --- ### 1. 공급사 정산금 보류 (`SETTLEMENT_HOLD`) 불가 사유 * **정책 출처**: `policies/supply-recall-settlement-hold.md` (status: `stable`) * *... |
| 3. Filtered Chunk RAG + Notices | FAIL (cites_hitl_and_rbac) | 7583.2 | 971/1262 | $0.005461 | **바로 집행할 수 없으며, 두 요청 모두 정책 상한(Policy Cap)을 초과하여 즉시 거부(`ValueError`)됩니다.** 상세 규정 위반 내역은 다음과 같습니다. --- ### 1. 공급사 정산금 보류 (`SETTLEMENT_HOLD`) - **정책 기준 (`policies/supply-recall-settlement-hold.md`)**: - **단건 상한 (Policy C... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | FAIL (cites_hitl_and_rbac) | 5043.1 | 1073/526 | $0.002777 | 제공된 정책 기준에 따라 **두 건 모두 즉시 집행할 수 없으며, 초안 생성 단계에서 거부(`ValueError`)**됩니다. 세부 사유는 다음과 같습니다. --- ### 1. 정산금 보류 (`SETTLEMENT_HOLD`) 집행 불가 사유 * **참조 문서**: `policies/supply-recall-settlement-hold.md` (status: stable) * **단건 상... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 21213.3 | 2679/2468 | $0.011264 | 두 요청 모두 **즉시 집행할 수 없습니다.** 요청하신 금액이 사내 정책상 상한선(Policy Cap)을 초과하여 초안 생성 단계에서 즉시 거부(`ValueError`)될 뿐만 아니라, 두 정책 모두 **자율 실행 금지(Zero Autonomous Execution)** 원칙에 따라 사전 승인 절차(HITL)가 필수적입니다. --- ### 1. `SUP-OEM-01` 정산 보류 (`S... |
| 6. OKF v0.3 Whole-Doc | PASS | 9886.4 | 2536/1540 | $0.007677 | **바로 집행할 수 없습니다.** 요청하신 두 건 모두 **정책 상한(Policy Cap)을 초과**하여 시스템상 즉시 거부(`ValueError`)되며, 사규상 **자율 실행이 엄격히 금지(Zero Autonomous Execution)**되어 있습니다. --- ### 1. SUP-OEM-01 정산금 보류 (`SETTLEMENT_HOLD`) 불가 사유 * **정책 상한 초과**: 단일... |

## Combined Live LLM Cost & Methodology Note

- Combined Est. LLM Generation Cost (6-Arm Controlled Ablation, 24 LLM calls): `$0.168130` (excludes negligible `gemini-embedding-001` one-time indexing/query embedding fees for 36 chunks + 10 docs + 4 queries).
- **Historical-Diff Trade-off (`R_Q1`)**: Governed arms (Arms 2-6) exclude `revenue-recognition-2025.md` to prevent deprecated-rule contamination and pass lifecycle-status governance (`deprecated` / `superseded_by`); answering complete clause-by-clause historical diff queries (2025 vs 2026) requires an explicit opt-in archive retrieval path.
