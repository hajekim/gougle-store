---
okf_version: "0.3"
title: "구오글스토어 리테일 도메인 지식 인덱스 (OKF v0.3)"
tags: ["index", "guoglestore", "retail"]
---

# 구오글스토어(GuogleStore) 도메인 지식 번들 (OKF v0.3)

구오글스토어 도메인 지식 번들은 온·오프라인 통합 리테일 데이터셋(`bigquery://<PROJECT_ID>/guoglestore_raw`, `bigquery://<PROJECT_ID>/guoglestore_mart`)의 비정형 회계 정책, 지표 정의, 테이블 운영 주의사항 및 장애 이력을 관리합니다[^1].

## 탐색 디렉터리
- [지표 정의 (`metrics/index.md`)](metrics/index.md): GMV, 순매출(Net Recognized Revenue) 공식
- [테이블 운영 가이드 (`tables/index.md`)](tables/index.md): `mart_retail_net_revenue_monthly`, `raw_orders`
- [정책·장애·초안 문서 (`policies/index.md`)](policies/index.md): 2026 현행 매출 정책(`stable`), 2026-08-15 PG 장애 사후보고서(`stable`), 공급망 정산 보류·VIP 쿠폰 Ops 정책(`stable`), 2025 구정책(`deprecated`), 2026 Q4 미승인 초안(`draft`)
- [변경 이력 (`log.md`)](log.md): 최신순(newest-first) 큐레이션 로그

[^1]: 정형 스키마(테이블·컬럼·계보)의 SSOT는 BigQuery `AGENTS` 데이터셋이며, 구오글스토어 OKF 번들은 문서 생명주기(`draft`, `stable`, `deprecated`)와 3단계 신뢰 등급(`human-reviewed`, `machine-confirmed`, `unverified`)을 분리 관리합니다.
