---
okf_version: "0.3"
title: "지표 인덱스 (Metrics)"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T09:00:00Z"
  by: "okf-curator"
verified:
  at: "2026-09-20T10:00:00Z"
  by: "재무총괄(Finance Controller)"
tags: ["metrics", "index"]
---

# 핵심 리테일 지표 인덱스

- [GMV (거래액)](gmv.md): 결제월 KST 기준, VAT 10% 포함, `order_status IN ('paid', 'confirmed') AND item_status != 'canceled'`
- [순매출 (Net Recognized Revenue)](net-recognized-revenue.md): 한국 부가가치세법 제29조 제5항 기반 VAT 제외 공급가액, `UNION ALL` 반품완료월(`completed_date`) 차감
