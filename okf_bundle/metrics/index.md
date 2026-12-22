# 핵심 리테일 지표 인덱스

- [GMV (거래액)](gmv.md): 결제월 KST 기준, VAT 10% 포함, `order_status IN ('paid', 'confirmed') AND item_status != 'canceled'`
- [순매출 (Net Recognized Revenue)](net-recognized-revenue.md): 부가가치세법 제29조 제5항(매출에누리 선차감) 및 사내 구매확정 회계 정책(K-IFRS 1115 가정) 기반 VAT 제외 공급가액, `UNION ALL` 반품완료월(`completed_date`) 차감
