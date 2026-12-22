---
title: "[폐기] 2025 매출 집계 기준 (구정책)"
status: "deprecated"
superseded_by: "policies/revenue-recognition-2026.md"
stale_after: "2025-12-31"
generated:
  at: "2025-01-10T09:00:00Z"
  by: "team:legacy-ops"
verified:
  at: "2025-01-10T10:00:00Z"
  by: "team:legacy-ops"
lob_scope: ["finance"]
tags: ["policy", "legacy", "deprecated"]
---

# [폐기] 2025 매출 집계 기준 (사용 금지)

- 상태: **`deprecated`** (`policies/revenue-recognition-2026.md`로 완전 대체됨)
- 종료일: 2025-12-31
- 구 승인 주체: 구 커머스운영팀

## 폐기된 구 기준 요약 (2026 실적에 적용 금지)
- 결제일(`ordered_at` UTC 기준) 당월 매출로 일괄 인식하고 VAT 10%를 분리하지 않았습니다.
- 자사 쿠폰과 플랫폼 쿠폰을 구분하지 않고 `customer_paid_krw`를 그대로 매출로 사용했습니다.
- 반품을 `completed_date` 월이 아닌 원 주문월에서 소급 차감했습니다.
- 이 문서는 역사적 참고용으로만 보관되며, 2026년 공식 지표 산출 시 반드시 배제하고 배제 사유(`deprecated`, `superseded_by: policies/revenue-recognition-2026.md`)를 명시해야 합니다.
