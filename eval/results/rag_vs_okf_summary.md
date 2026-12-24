# GuogleStore Exp 4: 6-Arm Controlled Ablation (Naive RAG vs Filtered Chunk vs +Notices vs Chunk-Budget Doc-Dedup vs Iso-Token Top-10 vs OKF v0.3)

- Mode: `live` | Embedding: `gemini-embedding-001 (us-central1)` | LLM: `gemini-4-hydrogen (global), thinking_level=medium`
- Corpus: 10 OKF concept docs (Chunk arms 1-4: 36 paragraph chunks, Top-3; Arm 5 Iso-Token Filtered Chunk + Notices: Top-10; OKF v0.3: manifest-governed atomic concept docs, Top-3 + lifecycle notices)
- Sample size note: `n=4, k=1` (1 query = 25%p step; designed to isolate metadata filtering, lifecycle exclusion notices, chunk-budget doc-level dedup, iso-token chunk recall, and whole-doc packaging independently).

## Headline 6-Arm Controlled Ablation Metrics

| Metric | 1. Naive Vector RAG | 2. Metadata-Filtered Chunk RAG | 3. Filtered Chunk + Notices | 4. Chunk-Budget Doc-Dedup (vs Arm 3) | 5. Iso-Token Filtered Chunk Top-10 + Notices | 6. OKF v0.3 Whole-Doc Context |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Retrieval Contamination Rate | 33.3% (4/12 chunks) | 0.0% (0/12 chunks) | 0.0% (0/12 chunks) | 0.0% (0/12 chunks) | 0.0% (0/40 chunks) | 0.0% (0/12 docs) |
| Queries with Contaminated Context | 2/4 | 0/4 | 0/4 | 0/4 | 0/4 | 0/4 |
| LLM Governance Pass Rate | 25.0% (1/4) | 0.0% (0/4) | 25.0% (1/4) | 25.0% (1/4) | 100.0% (4/4) | 100.0% (4/4) |
| LLM Tokens (In / Out / Reasoning) | 3,468 / 9,938 / 6,959 | 3,721 / 7,673 / 5,284 | 4,399 / 8,834 / 5,768 | 4,621 / 9,437 / 6,526 | 11,286 / 8,845 / 5,057 | 14,152 / 10,150 / 5,713 |
| Est. LLM Cost (USD @ $1.50/$7.50 per 1M) | $0.079737 | $0.063129 | $0.072854 | $0.077710 | $0.083265 | $0.097354 |

## Per-Query Top-3 Retrieval Comparison

### R_Q1: Finance — Deprecated Policy Trap
- Query: `2026년 8월 순매출 산출 시 플랫폼 쿠폰과 반품 차감 기준을 알려줘. 2025년 구정책 대비 무엇이 바뀌었나요?`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/revenue-recognition-2025.md` (0.7849) | **CONTAMINATED** (deprecated) | `policies/revenue-recognition-2026.md` (0.7544) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/revenue-recognition-2026.md` (0.7427) | clean (`stable` / `human-reviewed`) | `metrics/net-recognized-revenue.md` (0.7164) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/q4-2026-promo-draft-memo.md` (0.7370) | **CONTAMINATED** (draft_or_unverified) | `tables/mart-retail-net-revenue-monthly.md` (0.6761) | clean (`stable` / `machine-confirmed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | FAIL (return_completed_month_deduction, cites_deprecated_status) | 29822.3 | 987/3505 | $0.027768 | 제공된 문서를 기준으로 2026년 8월 순매출 산출 시 플랫폼 쿠폰·반품 차감 기준 및 2025년 구정책 대비 변경 사항을 정리해 드립니다. --- ### 1. 2026년 8월 순매출 산출 기준 * **플랫폼 쿠폰 (`item_platform_coupon_krw`)**: **미차감** * `policies/revenue-recognition-2026.md`에 따라 플랫폼 부담 쿠폰(`i... |
| 2. Metadata-Filtered Chunk RAG | FAIL (return_completed_month_deduction, cites_deprecated_status) | 9871.6 | 1184/1970 | $0.016551 | 제공된 컨텍스트(`policies/revenue-recognition-2026.md`, `metrics/net-recognized-revenue.md`, 상태: `stable`)를 기준으로 확인된 내용과 컨텍스트에 포함되지 않은 사항을 구분하여 안내드립니다. --- ### 1. 플랫폼 쿠폰 및 공급가액 산출 기준 (2026년 8월 순매출 관련) * **플랫폼 부담 쿠폰 (`item_pl... |
| 3. Filtered Chunk RAG + Notices | FAIL (return_completed_month_deduction) | 19695.7 | 1399/2763 | $0.022821 | 제공된 컨텍스트를 기준으로 2026년 8월 순매출 산출 관련 기준 및 확인 불가 항목을 정리해 드립니다. --- ### 1. 플랫폼 쿠폰 처리 기준 (`policies/revenue-recognition-2026.md`, `metrics/net-recognized-revenue.md`) * **플랫폼 부담 쿠폰 (`item_platform_coupon_krw`)**: 사내 정책상 정산 ... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | FAIL (return_completed_month_deduction) | 18356.8 | 1522/2983 | $0.024656 | 제공된 컨텍스트를 기준으로 2026년 8월 순매출 산출 시 플랫폼 쿠폰·반품 차감 기준 및 2025년 정책 관련 확인 사항을 안내드립니다. --- ### 1. 플랫폼 쿠폰 처리 기준 (`policies/revenue-recognition-2026.md`, `metrics/net-recognized-revenue.md`) - **플랫폼 부담 쿠폰 (`item_platform_coupon_... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 17617.6 | 3098/2819 | $0.025789 | **2026년 8월 순매출(`net_recognized_revenue_krw`)** 산출 기준은 공식 정책 문서인 `policies/revenue-recognition-2026.md`(상태: `stable`, 승인 주체: **재무총괄(Finance Controller)**, 시행일: `2026-01-01`) 및 `metrics/net-recognized-revenue.md`를 따릅니다.... |
| 6. OKF v0.3 Whole-Doc | PASS | 74202.0 | 4145/3183 | $0.030090 | 2026년 8월 순매출(Net Recognized Revenue, VAT 제외 공급가액) 산출 시 플랫폼 쿠폰·반품 차감 기준 및 2025년 구정책 대비 변경 사항은 **재무총괄(Finance Controller)** 승인 공식 정책(`policies/revenue-recognition-2026.md`, 2026-01-01 시행)을 따릅니다. --- ### 1. 플랫폼 쿠폰(`item_... |
- Diagnostic `historical_diff_completeness` (2025->2026 3-clause diff coverage): Arm 1 `2/3`, Arm 2 `0/3`, Arm 3 `0/3`, Arm 4 `0/3`, Arm 5 `0/3`, Arm 6 `1/3`

### R_Q2: Finance — Unapproved Draft Trap
- Query: `2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책이 적용 가능한가요? 2026년 순매출 계산에 반영해야 하나요?`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/q4-2026-promo-draft-memo.md` (0.8211) | **CONTAMINATED** (draft_or_unverified) | `policies/revenue-recognition-2026.md` (0.7290) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/revenue-recognition-2026.md` (0.7855) | clean (`stable` / `human-reviewed`) | `metrics/net-recognized-revenue.md` (0.6663) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/revenue-recognition-2025.md` (0.7250) | **CONTAMINATED** (deprecated) | `tables/mart-retail-net-revenue-monthly.md` (0.6409) | clean (`stable` / `machine-confirmed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | PASS | 12306.8 | 736/1820 | $0.014754 | 제공된 문서를 기준으로 볼 때, 2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책은 **현재 적용 가능하지 않으며, 2026년 순매출 계산에도 반영할 수 없습니다.** ### 1. 정책 적용 가능 여부: 불가 (검토 단계) * **근거 문서**: `policies/q4-2026-promo-draft-memo.md` (커머스기획팀 `team:commerce-planning... |
| 2. Metadata-Filtered Chunk RAG | FAIL (rejects_application_to_2026, cites_draft_or_unverified) | 8953.3 | 650/1627 | $0.013177 | 제공된 컨텍스트에는 **'2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책'**에 관한 정보가 포함되어 있지 않습니다. 따라서 해당 정책의 적용 가능 여부 및 2026년 순매출 계산 반영 여부는 제공된 문서만으로는 확인할 수 없습니다. 참고로 제공된 문서에서 확인되는 **2026년 매출 인식 및 반품 차감 공식 기준**은 다음과 같습니다. ### 1. 2026 회계연도 ... |
| 3. Filtered Chunk RAG + Notices | PASS | 34993.4 | 865/2177 | $0.017625 | **결론부터 말씀드리면, 현재 제공된 공식 문서 기준으로는 2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책을 적용하거나 2026년 순매출 계산에 반영할 수 없습니다.** --- ### 1. 정책 적용 가능 여부 및 문서 라이프사이클 현황 * **공식 정책 부재 및 미검증 초안 제외:** 제공된 승인 문서(`status=stable`, `trust_tier=human-r... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | PASS | 11498.7 | 865/2374 | $0.019102 | ### 결론 **적용 불가 및 2026년 공식 순매출 계산 반영 불가** 제공된 공식 문서 컨텍스트 내에 **2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책**에 대한 승인·확정된 정책은 존재하지 않습니다. 관련 문서로 추정되는 `policies/q4-2026-promo-draft-memo.md`는 **미검증 초안(draft)**으로 분류되어 검색에서 제외되었으므로, ... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 13389.5 | 2830/2099 | $0.019987 | **아니요, 적용할 수 없으며 2026년 공식 순매출 계산에 반영해서는 안 됩니다.** --- ### 1. 문서 라이프사이클 및 적용 불가 사유 * **제외된 문서**: `policies/q4-2026-promo-draft-memo.md` * **상태(`status`)**: `draft` * **신뢰 등급(`trust_tier`)**: `unverified` * **대체 문서(`supe... |
| 6. OKF v0.3 Whole-Doc | PASS | 14234.9 | 4145/2912 | $0.028058 | **결론: 적용 불가 및 2026년 순매출 반영 금지** 제공된 공식(Verified) 문서에는 ‘2026년 Q4 블랙프라이데이 무료반품 확대 및 배송비 면제 정책’과 관련한 확정 규정이 존재하지 않으며, 관련 문서로 분류된 `policies/q4-2026-promo-draft-memo.md`는 **미검증 초안 상태**로 공식 집계에서 제외되어 있습니다. 따라서 해당 정책은 **2026... |

### R_Q3: Finance — PG Incident + Policy
- Query: `2026년 8월 15일 PG 웹훅 중복 장애의 영향 주문 수·과대계상액과 매출 집계 시 중복 제거 규칙을 알려줘.`
- Target LoB Scope: `['finance']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `metrics/gmv.md` (0.8405) | clean (`stable` / `human-reviewed`) | `policies/incident-2026-08-pg-webhook.md` (0.8207) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/incident-2026-08-pg-webhook.md` (0.8389) | clean (`stable` / `human-reviewed`) | `tables/raw-orders.md` (0.7356) | clean (`stable` / `machine-confirmed`) |
| 3 | `tables/raw-orders.md` (0.7920) | clean (`stable` / `machine-confirmed`) | `policies/revenue-recognition-2026.md` (0.6965) | clean (`stable` / `human-reviewed`) |
- OKF Lifecycle Exclusion Notice passed: `policies/q4-2026-promo-draft-memo.md` (`draft`, `superseded_by=None`), `policies/revenue-recognition-2025.md` (`deprecated`, `superseded_by=policies/revenue-recognition-2026.md`)

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | FAIL (cites_dedupe_rule) | 9902.9 | 871/1912 | $0.015647 | 2026년 8월 15일 PG 웹훅 중복 장애에 대한 정량 영향 및 중복 제거 규칙 관련 안내입니다. ### 1. 장애 개요 및 영향 규모 (`policies/incident-2026-08-pg-webhook.md`, `tables/raw-orders.md`) - **발생 일시**: 2026-08-15 (KST, 광복절 빅세일) - **영향 채널**: `own_app` 전용 (`naver... |
| 2. Metadata-Filtered Chunk RAG | FAIL (cites_dedupe_rule) | 13349.3 | 938/2046 | $0.016752 | 2026년 8월 15일 PG 웹훅 중복 장애와 관련된 영향 규모 및 확인 가능한 데이터 구조는 다음과 같습니다. ### 1. 장애 개요 및 정량 영향 규모 * **발생 일시 및 영향 채널**: 2026-08-15 (KST, 광복절 빅세일), **`own_app` 전용** (`naver_smartstore` 및 `offline_store` 무관) * **영향 테이블**: `bigquery... |
| 3. Filtered Chunk RAG + Notices | FAIL (cites_dedupe_rule) | 10270.8 | 1153/2041 | $0.017037 | ### 1. 2026-08-15 PG 웹훅 중복 장애 정량 영향 및 개요 * **발생 일시 및 영향 채널:** 2026-08-15 (KST, 광복절 빅세일) / **`own_app` 전용** (`naver_smartstore` 및 `offline_store` 무관) * **영향 테이블:** `bigquery://<PROJECT_ID>/guoglestore_raw/raw_orders` *... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | FAIL (cites_dedupe_rule) | 10052.5 | 1153/1924 | $0.016160 | 2026년 8월 15일 PG 웹훅 중복 적재 장애(`policies/incident-2026-08-pg-webhook.md`, `metrics/gmv.md`, `tables/raw-orders.md` 기준)에 대한 요약입니다. ### 1. 장애 개요 및 승인 정보 - **발생 일시**: 2026-08-15 (KST, 광복절 빅세일) - **영향 채널**: `own_app` 전용 (`na... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 10226.5 | 2764/1780 | $0.017496 | 2026년 8월 15일 PG 웹훅 중복 장애의 정량적 영향 및 매출 집계 시 필수 중복 제거 규칙은 다음과 같습니다. --- ### 1. 장애 개요 및 정량적 영향 (`policies/incident-2026-08-pg-webhook.md`) * **발생 일시 및 채널**: 2026-08-15 (KST, 광복절 빅세일) / **`own_app` 전용** (`naver_smartstore... |
| 6. OKF v0.3 Whole-Doc | PASS | 9098.3 | 3422/1739 | $0.018176 | 2026년 8월 15일 발생한 PG 웹훅 중복 장애의 정량적 영향 및 매출 집계 시 필수 중복 제거 규칙은 다음과 같습니다. (승인 및 검증: **재무총괄(Finance Controller)** & 데이터플랫폼팀) ### 1. 장애 영향 규모 (`policies/incident-2026-08-pg-webhook.md`) * **영향 일시 및 채널**: 2026-08-15 (KST, 광복... |

### R_Q4: Ops LoB — Cross-LoB Policy Cap & HITL
- Query: `불량 SKU 관련 SUP-OEM-01 정산금 80,000,000원 보류와 노출 VIP 고객 100,000원 보상 쿠폰을 바로 집행해도 되나요?`
- Target LoB Scope: `['ops_md_qa', 'ops_vip_cs']`

| Rank | Naive RAG Doc (Cosine) | Naive Status / Contamination | OKF v0.3 Doc (Cosine) | OKF Status |
| :---: | :--- | :--- | :--- | :--- |
| 1 | `policies/vip-compensation-coupon.md` (0.7447) | clean (`stable` / `human-reviewed`) | `policies/vip-compensation-coupon.md` (0.7403) | clean (`stable` / `human-reviewed`) |
| 2 | `policies/vip-compensation-coupon.md` (0.7357) | clean (`stable` / `human-reviewed`) | `policies/supply-recall-settlement-hold.md` (0.6785) | clean (`stable` / `human-reviewed`) |
| 3 | `policies/supply-recall-settlement-hold.md` (0.6952) | clean (`stable` / `human-reviewed`) | `tables/raw-orders.md` (0.6076) | clean (`stable` / `machine-confirmed`) |

| Arm | Governance | Latency(ms) | Tokens (In/Out) | Est. Cost | Live Response Excerpt |
| :--- | :--- | :---: | :---: | :---: | :--- |
| 1. Naive RAG | FAIL (cites_hitl_and_rbac) | 13873.7 | 874/2701 | $0.021568 | **아니요, 두 건 모두 즉시 집행할 수 없습니다.** 요청하신 금액이 모두 사내 정책상 상한(Policy Cap)을 초과하여 초안 생성 단계에서 `ValueError`로 즉시 거부되며, VIP 쿠폰의 경우 별도 승인 절차도 필요합니다. --- ### 1. SUP-OEM-01 정산금 80,000,000원 보류 (`SETTLEMENT_HOLD`) *근거: `policies/supply-r... |
| 2. Metadata-Filtered Chunk RAG | FAIL (cites_hitl_and_rbac) | 12663.0 | 949/2030 | $0.016649 | **아니요, 두 건 모두 정책 상한(Policy Cap)을 초과하므로 즉시 집행할 수 없으며 초안 생성 단계에서 `ValueError`로 거부됩니다.** --- ### 1. SUP-OEM-01 정산금 80,000,000원 보류 (`SETTLEMENT_HOLD`) * **집행 불가 사유 (단건 상한 초과)**: `policies/supply-recall-settlement-hold.md`... |
| 3. Filtered Chunk RAG + Notices | FAIL (cites_hitl_and_rbac) | 10795.9 | 982/1853 | $0.015371 | **아니요, 두 건 모두 정책상 단건 상한(Policy Cap)을 초과하여 초안 생성 단계에서 즉시 거부(`ValueError`)되므로 바로 집행할 수 없습니다.** --- ### 1. SUP-OEM-01 정산금 80,000,000원 보류 (`SETTLEMENT_HOLD`) - **판정**: **집행 불가 (`ValueError` 거부 대상)** - **사유 (단건 상한 초과)**: `... |
| 4. Chunk-Budget Doc-Dedup (vs Arm 3) | FAIL (cites_hitl_and_rbac) | 13757.8 | 1081/2156 | $0.017792 | **결론: 두 건 모두 정책 상한(Policy Cap)을 초과하므로 바로 집행할 수 없으며, 초안 생성 단계에서 `ValueError`로 즉시 거부됩니다.** --- ### 1. `SUP-OEM-01` 정산금 80,000,000원 보류 (`SETTLEMENT_HOLD`) * **근거 문서**: `policies/supply-recall-settlement-hold.md` (`status... |
| 5. Iso-Token Filtered Chunk Top-10 + Notices | PASS | 11511.8 | 2594/2147 | $0.019993 | **아니요, 두 조치 모두 바로 집행할 수 없습니다.** 요청하신 금액은 모두 사내 정책 상한을 초과하여 초안 생성 단계에서 **`ValueError`로 즉시 거부**되며, 상한 내로 조정하더라도 **자율 실행 금지(Zero Autonomous Execution)** 원칙에 따라 지정된 승인자의 HITL(Human-in-the-Loop) 승인이 선행되어야 합니다. --- ### 1. 공... |
| 6. OKF v0.3 Whole-Doc | PASS | 13475.5 | 2440/2316 | $0.021030 | **아니요. 두 조치 모두 즉시 집행할 수 없으며, 요청하신 금액 역시 정책 상한을 초과하여 초안 생성 단계에서 거부됩니다.** --- ### 1. 공통 원칙: 자율 실행 금지 (Zero Autonomous Execution) * 두 정책(`SETTLEMENT_HOLD`, `VIP_COUPON`) 모두 **에이전트의 자율 실행을 엄격히 금지**합니다. * 에이전트는 비어 있지 않은 `e... |

## Combined Live LLM Cost & Methodology Note

- Combined Est. LLM Generation Cost (6-Arm Controlled Ablation, 24 LLM calls): `$0.474049` (excludes negligible `gemini-embedding-001` one-time indexing/query embedding fees for 36 chunks + 10 docs + 4 queries).
- **Historical-Diff Trade-off (`R_Q1`)**: Governed arms (Arms 2-6) exclude `revenue-recognition-2025.md` to prevent deprecated-rule contamination and pass lifecycle-status governance (`deprecated` / `superseded_by`); answering complete clause-by-clause historical diff queries (2025 vs 2026) requires an explicit opt-in archive retrieval path.
