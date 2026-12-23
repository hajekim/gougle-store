# 핵심 리테일 지표 인덱스

- [GMV (거래액)](gmv.md): 주문월(`ordered_at` KST) 기준, VAT 10% 포함, `order_status IN ('paid', 'confirmed') AND item_status != 'canceled'`
- [순매출 (Net Recognized Revenue)](net-recognized-revenue.md): 부가가치세법 제29조 제3·5항·제30조(제29조 제7항) 기반 VAT 제외 공급가액과 구오글스토어 사내 관리회계 귀속 기준(구매확정월 `confirmed_at` KST 인식 · `UNION ALL` 반품완료월 `completed_date` 차감; 법정 K-IFRS 1115 반품충당부채 별도)
