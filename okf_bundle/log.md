# OKF v0.3 변경 이력 (Newest-First)

## 2026-12-22
- `raw_order_items.confirmed_at` 구매확정 타임스탬프 도입에 맞춰 3-CTE `UNION ALL`(GMV=`ordered_at`, 인식 매출·순고객=`confirmed_at`, 반품 차감=`completed_date`) 및 `NUMERIC` 공급가액 정밀 반올림으로 `policies/revenue-recognition-2026.md`, `metrics/net-recognized-revenue.md`, `tables/mart-retail-net-revenue-monthly.md` 갱신.
- 공급가액 산출 근거를 부가가치세법 제29조 제3항·제5항·제30조(불분명 시 제29조 제7항 역산)로 정밀화하고, 반품완료월 차감 근거를 사내 관리회계·부가세 수정 기준으로 명확화(법정 K-IFRS 1115 반품충당부채 별도 계상 명시).

## 2026-09-21
- Ops LoB 정책 2건 신규 등록: `policies/supply-recall-settlement-hold.md` (`human:md-ops-lead`, `lob_scope: [ops_md_qa, finance]`, 상한 50,000,000 KRW) 및 `policies/vip-compensation-coupon.md` (`human:cs-ops-lead`, `lob_scope: [ops_vip_cs]`, 고객당 상한 50,000 KRW · 건당 총예산 상한 5,000,000 KRW).
- 전체 10개 OKF v0.3 문서에 `lob_scope` 메타데이터를 부여하여 Finance / Ops LoB 지식 경계를 명시.

## 2026-09-20
- `policies/q4-2026-promo-draft-memo.md` 등록 (`status: draft`, `verified.at < generated.at` → `unverified`).
- `policies/revenue-recognition-2026.md` 및 `tables/mart-retail-net-revenue-monthly.md`에 Non-additive `distinct_customers` 금지 규칙과 전체 소문자 Enum 목록 재확인 완료.

## 2026-08-20
- `policies/incident-2026-08-pg-webhook.md` 및 `tables/raw-orders.md`에 2026-08-15 광복절 빅세일 `own_app` PG 웹훅 중복 장애 영향액(18건, 중복 24행, 4,535,000 KRW) 반영 및 재무총괄(Finance Controller) 검증 완료.

## 2026-01-05
- 2026 회계연도 매출 인식 정책(`policies/revenue-recognition-2026.md`) 발효 및 2025 구정책(`policies/revenue-recognition-2025.md`) `deprecated` 전환.
