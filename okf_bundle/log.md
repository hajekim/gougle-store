---
okf_version: "0.3"
title: "OKF v0.3 큐레이션 변경 이력"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T09:00:00Z"
  by: "okf-curator"
verified:
  at: "2026-09-20T10:00:00Z"
  by: "재무총괄(Finance Controller)"
tags: ["changelog", "governance"]
---

# OKF v0.3 변경 이력 (Newest-First)

## 2026-09-20
- `policies/q4-2026-promo-draft-memo.md` 등록 (`status: draft`, `verified.at < generated.at` → `unverified`).
- `policies/revenue-recognition-2026.md` 및 `tables/mart-retail-net-revenue-monthly.md`에 Non-additive `distinct_customers` 금지 규칙과 전체 소문자 Enum 목록 재확인 완료.

## 2026-08-20
- `policies/incident-2026-08-pg-webhook.md` 및 `tables/raw-orders.md`에 2026-08-15 광복절 빅세일 `own_app` PG 웹훅 중복 장애 영향액(18건, 중복 24행, 4,535,000 KRW) 반영 및 재무총괄(Finance Controller) 검증 완료.

## 2026-01-05
- 2026 회계연도 매출 인식 정책(`policies/revenue-recognition-2026.md`) 발효 및 2025 구정책(`policies/revenue-recognition-2025.md`) `deprecated` 전환.
