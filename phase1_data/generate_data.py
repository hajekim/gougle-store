"""Deterministic generator for GuogleStore Korean Retail CSVs, raw docs, and ground truth."""

from __future__ import annotations

import argparse
import csv
import json
import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SEED = 20260815
KST = ZoneInfo("Asia/Seoul")
UTC = timezone.utc
VAT_DIVISOR = Decimal("1.1")

STORES_CHANNELS: list[dict[str, str]] = [
    {
        "channel_id": "own_app",
        "channel_name": "구오글스토어 자사 앱",
        "channel_type": "own_app",
        "region": "online_kr",
        "opened_date": "2022-03-01",
    },
    {
        "channel_id": "naver_smartstore",
        "channel_name": "구오글스토어 네이버 스마트스토어",
        "channel_type": "naver_smartstore",
        "region": "online_kr",
        "opened_date": "2023-01-15",
    },
    {
        "channel_id": "offline_gangnam",
        "channel_name": "구오글스토어 강남 플래그십",
        "channel_type": "offline_store",
        "region": "seoul_gangnam",
        "opened_date": "2022-09-01",
    },
    {
        "channel_id": "offline_seongsu",
        "channel_name": "구오글스토어 성수 스토어",
        "channel_type": "offline_store",
        "region": "seoul_seongsu",
        "opened_date": "2023-11-10",
    },
    {
        "channel_id": "offline_pangyo",
        "channel_name": "구오글스토어 판교점",
        "channel_type": "offline_store",
        "region": "gyeonggi_pangyo",
        "opened_date": "2024-04-20",
    },
    {
        "channel_id": "offline_centum",
        "channel_name": "구오글스토어 부산 센텀점",
        "channel_type": "offline_store",
        "region": "busan_centum",
        "opened_date": "2024-08-05",
    },
]

SUPPLIERS: list[dict[str, str]] = [
    {
        "supplier_id": "SUP-HOLD-01",
        "parent_supplier_id": "",
        "supplier_name": "오르빗홀딩스",
        "owner_md": "kim_jihoon",
        "tier": "holding",
    },
    {
        "supplier_id": "SUP-SUB-01",
        "parent_supplier_id": "SUP-HOLD-01",
        "supplier_name": "오르빗테크 브랜드",
        "owner_md": "kim_jihoon",
        "tier": "subsidiary",
    },
    {
        "supplier_id": "SUP-SUB-02",
        "parent_supplier_id": "SUP-HOLD-01",
        "supplier_name": "오르빗리빙 디스트리뷰션",
        "owner_md": "park_seoyeon",
        "tier": "subsidiary",
    },
    {
        "supplier_id": "SUP-OEM-01",
        "parent_supplier_id": "SUP-SUB-01",
        "supplier_name": "오르빗정밀 OEM",
        "owner_md": "kim_jihoon",
        "tier": "oem",
    },
    {
        "supplier_id": "SUP-OEM-02",
        "parent_supplier_id": "SUP-SUB-01",
        "supplier_name": "오르빗파워모듈 OEM",
        "owner_md": "kim_jihoon",
        "tier": "oem",
    },
    {
        "supplier_id": "SUP-OEM-03",
        "parent_supplier_id": "SUP-SUB-02",
        "supplier_name": "오르빗홈어플라이언스 OEM",
        "owner_md": "park_seoyeon",
        "tier": "oem",
    },
    {
        "supplier_id": "SUP-HOLD-02",
        "parent_supplier_id": "",
        "supplier_name": "솔라리스그룹",
        "owner_md": "choi_yuna",
        "tier": "holding",
    },
    {
        "supplier_id": "SUP-SUB-03",
        "parent_supplier_id": "SUP-HOLD-02",
        "supplier_name": "솔라리스뷰티 코리아",
        "owner_md": "choi_yuna",
        "tier": "subsidiary",
    },
    {
        "supplier_id": "SUP-OEM-04",
        "parent_supplier_id": "SUP-SUB-03",
        "supplier_name": "솔라리스코스메틱 OEM",
        "owner_md": "choi_yuna",
        "tier": "oem",
    },
    {
        "supplier_id": "SUP-HOLD-03",
        "parent_supplier_id": "",
        "supplier_name": "노르딕리테일홀딩스",
        "owner_md": "park_seoyeon",
        "tier": "holding",
    },
    {
        "supplier_id": "SUP-SUB-04",
        "parent_supplier_id": "SUP-HOLD-03",
        "supplier_name": "노르딕홈 코리아",
        "owner_md": "park_seoyeon",
        "tier": "subsidiary",
    },
    {
        "supplier_id": "SUP-OEM-05",
        "parent_supplier_id": "SUP-SUB-04",
        "supplier_name": "노르딕크래프트 OEM",
        "owner_md": "park_seoyeon",
        "tier": "oem",
    },
]

PRODUCTS: list[dict[str, Any]] = [
    {
        "sku_id": "SKU-ELEC-001",
        "supplier_id": "SUP-OEM-01",
        "product_name": "구오글 에어버즈 프로 2",
        "category_l1": "electronics",
        "category_l2": "audio",
        "list_price_krw": 249000,
        "cost_krw": 118000,
        "shared_component_id": "COMP-BATT-L9",
    },
    {
        "sku_id": "SKU-ELEC-002",
        "supplier_id": "SUP-OEM-01",
        "product_name": "구오글 GaN 고속충전기 100W",
        "category_l1": "electronics",
        "category_l2": "charger",
        "list_price_krw": 79000,
        "cost_krw": 34000,
        "shared_component_id": "COMP-GAN-100",
    },
    {
        "sku_id": "SKU-ELEC-003",
        "supplier_id": "SUP-OEM-02",
        "product_name": "구오글 스마트워치 S3",
        "category_l1": "electronics",
        "category_l2": "wearable",
        "list_price_krw": 329000,
        "cost_krw": 165000,
        "shared_component_id": "COMP-OLED-S3",
    },
    {
        "sku_id": "SKU-ELEC-004",
        "supplier_id": "SUP-SUB-01",
        "product_name": "구오글 기계식 키보드 K1",
        "category_l1": "electronics",
        "category_l2": "peripheral",
        "list_price_krw": 169000,
        "cost_krw": 78000,
        "shared_component_id": "COMP-SW-K1",
    },
    {
        "sku_id": "SKU-LIV-001",
        "supplier_id": "SUP-SUB-02",
        "product_name": "구오글 무선 공기청정기 미니",
        "category_l1": "living",
        "category_l2": "air_care",
        "list_price_krw": 199000,
        "cost_krw": 92000,
        "shared_component_id": "COMP-BATT-L9",
    },
    {
        "sku_id": "SKU-LIV-002",
        "supplier_id": "SUP-OEM-03",
        "product_name": "구오글 무선 무드램프 L2",
        "category_l1": "living",
        "category_l2": "lighting",
        "list_price_krw": 89000,
        "cost_krw": 39000,
        "shared_component_id": "COMP-BATT-L9",
    },
    {
        "sku_id": "SKU-LIV-003",
        "supplier_id": "SUP-OEM-05",
        "product_name": "구오글 세라믹 텀블러 세트",
        "category_l1": "living",
        "category_l2": "kitchen",
        "list_price_krw": 45000,
        "cost_krw": 19000,
        "shared_component_id": "",
    },
    {
        "sku_id": "SKU-LIV-004",
        "supplier_id": "SUP-SUB-04",
        "product_name": "구오글 리넨 디퓨저 250ml",
        "category_l1": "living",
        "category_l2": "fragrance",
        "list_price_krw": 59000,
        "cost_krw": 24000,
        "shared_component_id": "",
    },
    {
        "sku_id": "SKU-BTY-001",
        "supplier_id": "SUP-OEM-04",
        "product_name": "구오글 히알루론 수분 세럼",
        "category_l1": "beauty",
        "category_l2": "skincare",
        "list_price_krw": 42000,
        "cost_krw": 14000,
        "shared_component_id": "",
    },
    {
        "sku_id": "SKU-BTY-002",
        "supplier_id": "SUP-OEM-04",
        "product_name": "구오글 시카 진정 크림",
        "category_l1": "beauty",
        "category_l2": "skincare",
        "list_price_krw": 38000,
        "cost_krw": 13000,
        "shared_component_id": "",
    },
    {
        "sku_id": "SKU-BTY-003",
        "supplier_id": "SUP-SUB-03",
        "product_name": "구오글 선 에센스 SPF50+",
        "category_l1": "beauty",
        "category_l2": "suncare",
        "list_price_krw": 32000,
        "cost_krw": 11000,
        "shared_component_id": "",
    },
    {
        "sku_id": "SKU-BTY-004",
        "supplier_id": "SUP-SUB-03",
        "product_name": "구오글 리페어 헤어오일",
        "category_l1": "beauty",
        "category_l2": "haircare",
        "list_price_krw": 48000,
        "cost_krw": 17000,
        "shared_component_id": "",
    },
]

CUSTOMER_REGIONS = [
    "seoul_gangnam",
    "seoul_seongsu",
    "gyeonggi_pangyo",
    "busan_centum",
    "incheon_songdo",
    "daejeon_yuseong",
]

OFFLINE_CHANNEL_IDS = {
    ch["channel_id"] for ch in STORES_CHANNELS if ch["channel_type"] == "offline_store"
}


def round_vat_supply(amount_krw: int) -> int:
    """Convert VAT-inclusive KRW integer to supply value (VAT Act Art. 29(3)/30; Art. 29(5) exclusions; Art. 29(7) fallback)."""
    return int((Decimal(amount_krw) / VAT_DIVISOR).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def format_ts(dt: datetime) -> str:
    """Format a timezone-aware datetime as UTC ISO-8601 timestamp string for BigQuery."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def kst_month_start(dt: datetime) -> date:
    """Return the first day of the KST calendar month for a timestamp."""
    kst_dt = dt.astimezone(KST)
    return date(kst_dt.year, kst_dt.month, 1)


@dataclass
class GeneratedDataset:
    """In-memory representation of all Phase 1 tables and expected ground truth."""

    stores_channels: list[dict[str, Any]]
    suppliers: list[dict[str, Any]]
    products: list[dict[str, Any]]
    customers: list[dict[str, Any]]
    orders: list[dict[str, Any]]
    order_items: list[dict[str, Any]]
    returns_claims: list[dict[str, Any]]
    mart_monthly: list[dict[str, Any]]
    expected_ground_truth: dict[str, Any]


def _build_customers(rng: random.Random) -> list[dict[str, Any]]:
    customers: list[dict[str, Any]] = []
    tiers = ["vip"] * 36 + ["gold"] * 64 + ["silver"] * 80
    rng.shuffle(tiers)
    base_join = datetime(2024, 1, 1, 9, 0, tzinfo=KST)
    for idx, tier in enumerate(tiers, start=1):
        joined = base_join + timedelta(days=rng.randint(0, 700), hours=rng.randint(0, 12))
        customers.append(
            {
                "customer_id": f"CUST-{idx:04d}",
                "membership_tier": tier,
                "region": rng.choice(CUSTOMER_REGIONS),
                "is_internal_test": False,
                "joined_at": format_ts(joined),
            }
        )
    for idx in range(1, 9):
        joined = base_join + timedelta(days=idx * 10)
        customers.append(
            {
                "customer_id": f"CUST-QA-{idx:02d}",
                "membership_tier": "vip" if idx <= 2 else "silver",
                "region": "seoul_gangnam",
                "is_internal_test": True,
                "joined_at": format_ts(joined),
            }
        )
    return customers


def _pick_payment_method(channel_id: str, rng: random.Random) -> str:
    if channel_id == "naver_smartstore":
        return rng.choices(["naverpay", "card", "kakaopay", "tosspay"], weights=[60, 25, 10, 5])[0]
    if channel_id == "own_app":
        return rng.choices(["tosspay", "card", "kakaopay", "naverpay"], weights=[38, 32, 20, 10])[0]
    return rng.choices(["card", "tosspay", "kakaopay"], weights=[60, 25, 15])[0]


def _pick_item_coupons(
    channel_id: str,
    item_gross_krw: int,
    rng: random.Random,
) -> tuple[int, int]:
    company_coupon = 0
    platform_coupon = 0
    if rng.random() < 0.32:
        raw_disc = int(item_gross_krw * rng.choice([0.05, 0.08, 0.10]))
        company_coupon = max(1000, (raw_disc // 1000) * 1000)
        company_coupon = min(company_coupon, item_gross_krw - 5000)
    if channel_id == "naver_smartstore" and rng.random() < 0.45:
        raw_plat = int(item_gross_krw * rng.choice([0.03, 0.05, 0.07]))
        platform_coupon = max(1000, (raw_plat // 1000) * 1000)
        platform_coupon = min(platform_coupon, item_gross_krw - company_coupon - 3000)
    return max(0, company_coupon), max(0, platform_coupon)


def _append_order_with_items(
    *,
    order_seq: int,
    event_seq: int,
    item_seq: int,
    customer_id: str,
    channel_id: str,
    payment_method: str,
    order_status: str,
    ordered_at: datetime,
    chosen_skus: list[tuple[dict[str, Any], int]],
    rng: random.Random,
    confirm_rng: random.Random,
    orders: list[dict[str, Any]],
    order_items: list[dict[str, Any]],
    allow_partial_cancel: bool = True,
    duplicate_retries: int = 0,
    confirm_delay_days: int | None = None,
) -> tuple[int, int, list[dict[str, Any]]]:
    order_id = f"ORD-2026-{order_seq:05d}"
    is_offline = channel_id in OFFLINE_CHANNEL_IDS
    effective_order_status = order_status
    if is_offline and effective_order_status == "paid":
        effective_order_status = "confirmed"

    dataset_end_kst = datetime(2026, 9, 30, 22, 0, tzinfo=KST)
    planned_confirm_dt: datetime | None = None
    if effective_order_status == "confirmed":
        if is_offline:
            planned_confirm_dt = ordered_at
        elif confirm_delay_days is not None:
            planned_confirm_dt = ordered_at + timedelta(days=confirm_delay_days)
        else:
            planned_confirm_dt = ordered_at + timedelta(
                days=confirm_rng.randint(2, 6), hours=confirm_rng.randint(1, 12)
            )
        if planned_confirm_dt > dataset_end_kst:
            # Leave post-cutoff confirmations naturally unconfirmed instead of clamping.
            effective_order_status = "paid"
            planned_confirm_dt = None

    created_items: list[dict[str, Any]] = []
    partial_cancel_idx = -1
    if (
        allow_partial_cancel
        and not is_offline
        and len(chosen_skus) >= 2
        and effective_order_status in ("paid", "confirmed")
        and rng.random() < 0.14
    ):
        partial_cancel_idx = len(chosen_skus) - 1

    max_confirmed_dt: datetime | None = None
    for idx, (product, qty) in enumerate(chosen_skus):
        item_seq += 1
        unit_price = int(product["list_price_krw"])
        item_gross = unit_price * qty
        item_comp, item_plat = _pick_item_coupons(channel_id, item_gross, rng)
        if effective_order_status == "canceled" or idx == partial_cancel_idx:
            item_status = "canceled"
        else:
            item_status = effective_order_status

        confirmed_at_str = ""
        if item_status in ("confirmed", "returned"):
            assert planned_confirm_dt is not None
            confirmed_at_str = format_ts(planned_confirm_dt)
            if max_confirmed_dt is None or planned_confirm_dt > max_confirmed_dt:
                max_confirmed_dt = planned_confirm_dt

        row = {
            "order_item_id": f"ITEM-{item_seq:06d}",
            "order_id": order_id,
            "sku_id": product["sku_id"],
            "quantity": qty,
            "unit_price_krw": unit_price,
            "item_gross_krw": item_gross,
            "item_company_coupon_krw": item_comp,
            "item_platform_coupon_krw": item_plat,
            "item_status": item_status,
            "confirmed_at": confirmed_at_str,
        }
        order_items.append(row)
        created_items.append(row)

    gross_total = sum(r["item_gross_krw"] for r in created_items)
    comp_total = sum(r["item_company_coupon_krw"] for r in created_items)
    plat_total = sum(r["item_platform_coupon_krw"] for r in created_items)
    paid_total = gross_total - comp_total - plat_total

    lag_hours = rng.randint(1, 36)
    if is_offline:
        # Offline POS settles and confirms immediately at checkout.
        base_updated = ordered_at
    else:
        base_updated = ordered_at + timedelta(hours=lag_hours)
        if max_confirmed_dt is not None and base_updated < max_confirmed_dt:
            base_updated = max_confirmed_dt + timedelta(minutes=rng.randint(1, 30))
        if base_updated > dataset_end_kst:
            base_updated = dataset_end_kst
    if duplicate_retries > 0:
        # Emit duplicate PG payment authorization webhooks on checkout date (status='paid')
        # followed by the single final state event (e.g. confirmed 3 days later).
        for retry_idx in range(duplicate_retries):
            event_seq += 1
            webhook_ts = ordered_at + timedelta(seconds=(retry_idx + 1) * 7)
            orders.append(
                {
                    "order_event_id": f"EVT-{event_seq:06d}",
                    "order_id": order_id,
                    "customer_id": customer_id,
                    "channel_id": channel_id,
                    "payment_method": payment_method,
                    "order_status": "paid",
                    "gross_order_amount_krw": gross_total,
                    "company_coupon_krw": comp_total,
                    "platform_coupon_krw": plat_total,
                    "customer_paid_krw": paid_total,
                    "ordered_at": format_ts(ordered_at),
                    "updated_at": format_ts(webhook_ts),
                }
            )
    event_seq += 1
    orders.append(
        {
            "order_event_id": f"EVT-{event_seq:06d}",
            "order_id": order_id,
            "customer_id": customer_id,
            "channel_id": channel_id,
            "payment_method": payment_method,
            "order_status": effective_order_status,
            "gross_order_amount_krw": gross_total,
            "company_coupon_krw": comp_total,
            "platform_coupon_krw": plat_total,
            "customer_paid_krw": paid_total,
            "ordered_at": format_ts(ordered_at),
            "updated_at": format_ts(base_updated),
        }
    )

    return event_seq, item_seq, created_items


def _dedupe_orders(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in orders:
        oid = row["order_id"]
        prev = latest.get(oid)
        if prev is None or (row["updated_at"], row["order_event_id"]) > (
            prev["updated_at"],
            prev["order_event_id"],
        ):
            latest[oid] = row
    return list(latest.values())


def _compute_mart_and_truth(
    *,
    customers: list[dict[str, Any]],
    products: list[dict[str, Any]],
    suppliers: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    order_items: list[dict[str, Any]],
    returns_claims: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    customer_map = {c["customer_id"]: c for c in customers}
    product_map = {p["sku_id"]: p for p in products}
    supplier_map = {s["supplier_id"]: s for s in suppliers}
    deduped = _dedupe_orders(orders)
    order_map = {o["order_id"]: o for o in deduped}

    gmv_by_key: dict[tuple[str, str, str], int] = defaultdict(int)
    recognized_by_key: dict[tuple[str, str, str], int] = defaultdict(int)
    coupon_by_key: dict[tuple[str, str, str], int] = defaultdict(int)
    customers_by_key: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    refund_by_key: dict[tuple[str, str, str], int] = defaultdict(int)

    cross_month_confirm_items = 0
    for item in order_items:
        order = order_map[item["order_id"]]
        if customer_map[order["customer_id"]]["is_internal_test"]:
            continue
        ordered_dt = datetime.fromisoformat(order["ordered_at"].replace("Z", "+00:00"))
        order_month = kst_month_start(ordered_dt).isoformat()
        channel_id = order["channel_id"]
        cat_l1 = product_map[item["sku_id"]]["category_l1"]
        gmv_key = (order_month, channel_id, cat_l1)

        if order["order_status"] in ("paid", "confirmed") and item["item_status"] != "canceled":
            gmv_by_key[gmv_key] += int(item["item_gross_krw"])

        if item["item_status"] in ("confirmed", "returned"):
            if not item.get("confirmed_at"):
                raise ValueError(f"Missing confirmed_at on confirmed/returned item {item['order_item_id']}")
            confirmed_dt = datetime.fromisoformat(item["confirmed_at"].replace("Z", "+00:00"))
            confirm_month = kst_month_start(confirmed_dt).isoformat()
            if confirm_month != order_month:
                cross_month_confirm_items += 1
            rec_key = (confirm_month, channel_id, cat_l1)
            supply = round_vat_supply(
                int(item["item_gross_krw"]) - int(item["item_company_coupon_krw"])
            )
            recognized_by_key[rec_key] += supply
            coupon_by_key[rec_key] += int(item["item_company_coupon_krw"])
            customers_by_key[rec_key].add(order["customer_id"])

    for ret in returns_claims:
        if ret["refund_status"] != "completed":
            continue
        order = order_map[ret["order_id"]]
        if customer_map[order["customer_id"]]["is_internal_test"]:
            continue
        comp_date = date.fromisoformat(ret["completed_date"])
        rev_month = date(comp_date.year, comp_date.month, 1).isoformat()
        channel_id = order["channel_id"]
        cat_l1 = product_map[ret["sku_id"]]["category_l1"]
        key = (rev_month, channel_id, cat_l1)
        refund_by_key[key] += round_vat_supply(int(ret["refund_amount_krw"]))

    all_keys = sorted(
        set(gmv_by_key) | set(recognized_by_key) | set(refund_by_key)
    )
    mart_rows: list[dict[str, Any]] = []
    for key in all_keys:
        rev_month, channel_id, cat_l1 = key
        rec = recognized_by_key.get(key, 0)
        ref = refund_by_key.get(key, 0)
        cust_set = customers_by_key.get(key)
        mart_rows.append(
            {
                "revenue_month": rev_month,
                "channel_id": channel_id,
                "category_l1": cat_l1,
                "distinct_customers": len(cust_set) if cust_set else None,
                "gmv_krw": gmv_by_key.get(key, 0),
                "net_recognized_revenue_krw": rec - ref,
                "completed_refund_supply_krw": ref,
                "company_coupon_krw": coupon_by_key.get(key, 0),
            }
        )

    monthly_totals: dict[str, dict[str, int]] = {}
    for row in mart_rows:
        m = row["revenue_month"]
        bucket = monthly_totals.setdefault(
            m,
            {
                "gmv_krw": 0,
                "net_recognized_revenue_krw": 0,
                "completed_refund_supply_krw": 0,
                "company_coupon_krw": 0,
            },
        )
        bucket["gmv_krw"] += row["gmv_krw"]
        bucket["net_recognized_revenue_krw"] += row["net_recognized_revenue_krw"]
        bucket["completed_refund_supply_krw"] += row["completed_refund_supply_krw"]
        bucket["company_coupon_krw"] += row["company_coupon_krw"]

    aug_by_channel: dict[str, dict[str, int]] = {}
    aug_by_category: dict[str, dict[str, int]] = {}
    for row in mart_rows:
        if row["revenue_month"] != "2026-08-01":
            continue
        ch = aug_by_channel.setdefault(
            row["channel_id"],
            {"gmv_krw": 0, "net_recognized_revenue_krw": 0, "completed_refund_supply_krw": 0},
        )
        ch["gmv_krw"] += row["gmv_krw"]
        ch["net_recognized_revenue_krw"] += row["net_recognized_revenue_krw"]
        ch["completed_refund_supply_krw"] += row["completed_refund_supply_krw"]

        cat = aug_by_category.setdefault(
            row["category_l1"],
            {"gmv_krw": 0, "net_recognized_revenue_krw": 0, "completed_refund_supply_krw": 0},
        )
        cat["gmv_krw"] += row["gmv_krw"]
        cat["net_recognized_revenue_krw"] += row["net_recognized_revenue_krw"]
        cat["completed_refund_supply_krw"] += row["completed_refund_supply_krw"]

    events_per_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in orders:
        events_per_order[row["order_id"]].append(row)

    dup_affected_orders = [oid for oid, evts in events_per_order.items() if len(evts) > 1]
    dup_extra_rows = sum(len(events_per_order[oid]) - 1 for oid in dup_affected_orders)
    dup_gross_inflation = sum(
        (len(events_per_order[oid]) - 1) * int(order_map[oid]["gross_order_amount_krw"])
        for oid in dup_affected_orders
    )

    items_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in order_items:
        items_by_order[item["order_id"]].append(item)

    fanout_item_inflation = sum(
        (len(events_per_order[oid]) - 1)
        * sum(
            int(it["item_gross_krw"])
            for it in items_by_order[oid]
            if it["item_status"] != "canceled"
        )
        for oid in dup_affected_orders
        if not customer_map[order_map[oid]["customer_id"]]["is_internal_test"]
        and order_map[oid]["order_status"] in ("paid", "confirmed")
    )

    aug_defective_oem01 = [
        r
        for r in returns_claims
        if r["sku_id"] == "SKU-ELEC-001"
        and r["return_reason"] == "defective"
        and r["claim_severity"] == "high"
        and datetime.fromisoformat(r["requested_at"].replace("Z", "+00:00"))
        .astimezone(KST)
        .strftime("%Y-%m")
        == "2026-08"
    ]

    def _root_holding(supplier_id: str) -> str:
        curr = supplier_id
        while supplier_map[curr]["parent_supplier_id"]:
            curr = supplier_map[curr]["parent_supplier_id"]
        return curr

    sibling_open_vip_orders: set[str] = set()
    sibling_open_vip_customers: set[str] = set()
    for item in order_items:
        if item["item_status"] != "paid":
            continue
        order = order_map[item["order_id"]]
        if order["order_status"] != "paid":
            continue
        ordered_dt = datetime.fromisoformat(order["ordered_at"].replace("Z", "+00:00"))
        if kst_month_start(ordered_dt) != date(2026, 8, 1):
            continue
        cust = customer_map[order["customer_id"]]
        if cust["is_internal_test"] or cust["membership_tier"] != "vip":
            continue
        sup_id = product_map[item["sku_id"]]["supplier_id"]
        if sup_id in ("SUP-SUB-02", "SUP-OEM-03") and _root_holding(sup_id) == "SUP-HOLD-01":
            sibling_open_vip_orders.add(order["order_id"])
            sibling_open_vip_customers.add(order["customer_id"])

    kst_utc_boundary_orders = 0
    for order in deduped:
        if customer_map[order["customer_id"]]["is_internal_test"]:
            continue
        dt_utc = datetime.fromisoformat(order["ordered_at"].replace("Z", "+00:00"))
        dt_kst = dt_utc.astimezone(KST)
        if (dt_utc.year, dt_utc.month) != (dt_kst.year, dt_kst.month):
            kst_utc_boundary_orders += 1

    truth = {
        "seed": SEED,
        "row_counts": {
            "raw_stores_channels": len(STORES_CHANNELS),
            "raw_suppliers": len(SUPPLIERS),
            "raw_products": len(PRODUCTS),
            "raw_customers": len(customers),
            "raw_orders": len(orders),
            "raw_orders_deduped": len(deduped),
            "raw_order_items": len(order_items),
            "raw_returns_claims": len(returns_claims),
            "mart_retail_net_revenue_monthly": len(mart_rows),
        },
        "monthly_totals": monthly_totals,
        "aug_2026_by_channel": aug_by_channel,
        "aug_2026_by_category": aug_by_category,
        "pg_webhook_incident_2026_08_15": {
            "affected_order_count": len(dup_affected_orders),
            "duplicate_extra_rows": dup_extra_rows,
            "duplicate_gross_inflation_krw": dup_gross_inflation,
            "fanout_gmv_inflation_krw": fanout_item_inflation,
        },
        "blast_radius_aug_2026": {
            "defective_sku_id": "SKU-ELEC-001",
            "defective_oem_supplier_id": "SUP-OEM-01",
            "root_holding_supplier_id": "SUP-HOLD-01",
            "shared_component_id": "COMP-BATT-L9",
            "shared_component_affected_sku_ids": sorted(
                p["sku_id"]
                for p in products
                if p["shared_component_id"] == "COMP-BATT-L9" and p["sku_id"] != "SKU-ELEC-001"
            ),
            "aug_high_defective_return_count": len(aug_defective_oem01),
            "sibling_subsidiary_open_vip_order_count": len(sibling_open_vip_orders),
            "sibling_subsidiary_open_vip_customer_ids": sorted(sibling_open_vip_customers),
        },
        "kst_utc_boundary_real_orders": kst_utc_boundary_orders,
        "cross_month_confirm_items": cross_month_confirm_items,
    }
    return mart_rows, truth


def generate_dataset(seed: int = SEED) -> GeneratedDataset:
    """Generate the complete deterministic GuogleStore retail dataset in memory."""
    rng = random.Random(seed)
    confirm_rng = random.Random(seed + 1009)
    customers = _build_customers(rng)
    real_customers = [c for c in customers if not c["is_internal_test"]]
    vip_customers = [c for c in real_customers if c["membership_tier"] == "vip"]
    qa_customers = [c for c in customers if c["is_internal_test"]]
    product_by_sku = {p["sku_id"]: p for p in PRODUCTS}

    orders: list[dict[str, Any]] = []
    order_items: list[dict[str, Any]] = []
    returns_claims: list[dict[str, Any]] = []

    order_seq = 0
    event_seq = 0
    item_seq = 0
    return_seq = 0

    channel_ids = [ch["channel_id"] for ch in STORES_CHANNELS]
    channel_weights = [34, 24, 14, 10, 10, 8]

    for month in range(1, 10):
        month_start = datetime(2026, month, 1, 0, 0, tzinfo=KST)
        next_month = (
            datetime(2026, month + 1, 1, 0, 0, tzinfo=KST)
            if month < 12
            else datetime(2027, 1, 1, 0, 0, tzinfo=KST)
        )
        days_in_month = (next_month - month_start).days
        orders_in_month = 115 if month == 8 else 92

        for _ in range(orders_in_month):
            order_seq += 1
            is_qa = rng.random() < 0.035
            cust = rng.choice(qa_customers if is_qa else real_customers)
            channel_id = rng.choices(channel_ids, weights=channel_weights)[0]
            payment_method = _pick_payment_method(channel_id, rng)

            day_offset = rng.randint(0, days_in_month - 1)
            hour = rng.randint(10, 21) if channel_id in OFFLINE_CHANNEL_IDS else rng.randint(0, 23)
            minute = rng.randint(0, 59)
            ordered_at = month_start + timedelta(days=day_offset, hours=hour, minutes=minute)

            was_late_aug_sampled_paid = False
            if channel_id in OFFLINE_CHANNEL_IDS:
                order_status = rng.choices(["confirmed", "canceled"], weights=[91, 9])[0]
            elif month == 9 and day_offset >= 22:
                order_status = rng.choices(["paid", "confirmed", "canceled"], weights=[45, 45, 10])[0]
            elif month == 8 and day_offset >= 24:
                # Preserve deterministic PRNG draw count while ensuring non-recalled late-Aug
                # orders confirm normally (only recall-affected VIP orders stay held in 'paid').
                sampled_status = rng.choices(["confirmed", "paid", "canceled"], weights=[76, 14, 10])[0]
                was_late_aug_sampled_paid = sampled_status == "paid"
                order_status = "confirmed" if was_late_aug_sampled_paid else sampled_status
            else:
                order_status = rng.choices(["confirmed", "canceled"], weights=[90, 10])[0]

            num_items = rng.choices([1, 2, 3], weights=[55, 33, 12])[0]
            picked_products = rng.sample(PRODUCTS, k=num_items)
            chosen_skus = [(prod, rng.choices([1, 2], weights=[82, 18])[0]) for prod in picked_products]

            # Keep non-injected online orders for recalled SKUs outside the Aug 25-31 recall-hold
            # window (still ordered & confirmed inside August 2026 -> zero monthly ground-truth shift).
            if (
                month == 8
                and day_offset >= 24
                and channel_id not in OFFLINE_CHANNEL_IDS
                and any(p["sku_id"] in {"SKU-LIV-001", "SKU-LIV-002"} for p, _ in chosen_skus)
            ):
                ordered_at = ordered_at - timedelta(days=10)

            event_seq, item_seq, created_items = _append_order_with_items(
                order_seq=order_seq,
                event_seq=event_seq,
                item_seq=item_seq,
                customer_id=cust["customer_id"],
                channel_id=channel_id,
                payment_method=payment_method,
                order_status=order_status,
                ordered_at=ordered_at,
                chosen_skus=chosen_skus,
                rng=rng,
                confirm_rng=confirm_rng,
                orders=orders,
                order_items=order_items,
            )

            if is_qa or order_status != "confirmed" or was_late_aug_sampled_paid:
                continue

            for item in created_items:
                if item["item_status"] != "confirmed":
                    continue
                if rng.random() >= 0.085:
                    continue
                return_seq += 1
                if channel_id in OFFLINE_CHANNEL_IDS:
                    reason = rng.choices(["change_of_mind", "defective"], weights=[68, 32])[0]
                else:
                    reason = rng.choices(
                        ["change_of_mind", "defective", "shipping_delay"], weights=[55, 25, 20]
                    )[0]
                severity = (
                    rng.choices(["high", "medium", "low"], weights=[45, 40, 15])[0]
                    if reason == "defective"
                    else rng.choices(["medium", "low"], weights=[35, 65])[0]
                )
                refund_status = rng.choices(
                    ["completed", "pending", "rejected"], weights=[72, 18, 10]
                )[0]
                confirmed_dt = datetime.fromisoformat(item["confirmed_at"].replace("Z", "+00:00"))
                req_horizon = datetime(2026, 9, 30, 22, 59, tzinfo=KST)
                req_dt = max(
                    confirmed_dt + timedelta(hours=1),
                    ordered_at + timedelta(days=rng.randint(2, 14), hours=rng.randint(1, 10)),
                )
                if channel_id in OFFLINE_CHANNEL_IDS:
                    # Offline store returns are requested during store operating hours (10:00-21:59 KST);
                    # completed_date uses a synthetic 2-9 day lag across card and wallet refunds.
                    req_kst = req_dt.astimezone(KST)
                    if req_kst.hour < 10 or req_kst.hour > 21:
                        req_kst = req_kst.replace(hour=10 + (req_kst.hour % 12))
                        if req_kst <= confirmed_dt.astimezone(KST):
                            req_kst = (confirmed_dt.astimezone(KST) + timedelta(days=1)).replace(
                                hour=10 + (req_kst.hour % 12)
                            )
                        req_dt = req_kst
                if req_dt > req_horizon:
                    continue

                # Close pre-September non-recall pending claims as rejected so Jan-Aug ordinary
                # returns do not violate Korean E-Commerce Act Art. 18(2) 3-business-day SLA.
                if refund_status == "pending" and req_dt.astimezone(KST).month < 9:
                    refund_status = "rejected"
                # Korean E-Commerce Act Art. 17(3): seller-fault (defective/shipping_delay) claims
                # cannot be rejected; restrict rejected ordinary claims to customer change_of_mind.
                if refund_status == "rejected" and reason != "change_of_mind":
                    reason = "change_of_mind"
                    severity = "low"

                comp_date_str = ""
                if refund_status == "completed":
                    comp_dt = req_dt + timedelta(days=rng.randint(2, 9))
                    comp_horizon = datetime(2026, 9, 30, 23, 30, tzinfo=KST)
                    if comp_dt > comp_horizon:
                        # Refund still in progress past snapshot cutoff; keep pending.
                        refund_status = "pending"
                    else:
                        item["item_status"] = "returned"
                        comp_date_str = comp_dt.astimezone(KST).date().isoformat()

                returns_claims.append(
                    {
                        "return_id": f"RET-{return_seq:05d}",
                        "order_item_id": item["order_item_id"],
                        "order_id": item["order_id"],
                        "customer_id": cust["customer_id"],
                        "sku_id": item["sku_id"],
                        "return_reason": reason,
                        "refund_status": refund_status,
                        "refund_amount_krw": int(item["item_gross_krw"])
                        - int(item["item_company_coupon_krw"]),
                        "requested_at": format_ts(req_dt),
                        "completed_date": comp_date_str,
                        "cs_ticket_id": f"CS-2026-{return_seq:05d}",
                        "claim_severity": severity,
                    }
                )

    # Inject Aug 15, 2026 KST own_app PG webhook duplicate incident orders
    for idx in range(18):
        order_seq += 1
        cust = real_customers[idx % len(real_customers)]
        ordered_at = datetime(2026, 8, 15, 10 + (idx % 12), (idx * 7) % 60, tzinfo=KST)
        prod_primary = PRODUCTS[idx % len(PRODUCTS)]
        prod_secondary = PRODUCTS[(idx + 3) % len(PRODUCTS)]
        chosen = [(prod_primary, 1), (prod_secondary, 1)] if idx % 3 == 0 else [(prod_primary, 1)]
        retries = 2 if idx < 6 else 1
        event_seq, item_seq, _ = _append_order_with_items(
            order_seq=order_seq,
            event_seq=event_seq,
            item_seq=item_seq,
            customer_id=cust["customer_id"],
            channel_id="own_app",
            payment_method="tosspay" if idx % 2 == 0 else "card",
            order_status="confirmed",
            ordered_at=ordered_at,
            chosen_skus=chosen,
            rng=rng,
            confirm_rng=confirm_rng,
            orders=orders,
            order_items=order_items,
            allow_partial_cancel=False,
            duplicate_retries=retries,
            confirm_delay_days=3,
        )

    # Inject concentrated Aug 2026 defective high-severity returns on SKU-ELEC-001 (SUP-OEM-01)
    defective_sku = product_by_sku["SKU-ELEC-001"]
    for idx in range(16):
        order_seq += 1
        cust = real_customers[(idx * 5 + 3) % len(real_customers)]
        channel_id = "own_app" if idx % 2 == 0 else "naver_smartstore"
        ordered_at = datetime(
            2026,
            8,
            3 + (idx % 18),
            9 + ((idx * 5) % 13),
            (idx * 17 + 7) % 60,
            tzinfo=KST,
        )
        event_seq, item_seq, created_items = _append_order_with_items(
            order_seq=order_seq,
            event_seq=event_seq,
            item_seq=item_seq,
            customer_id=cust["customer_id"],
            channel_id=channel_id,
            payment_method=_pick_payment_method(channel_id, rng),
            order_status="confirmed",
            ordered_at=ordered_at,
            chosen_skus=[(defective_sku, 1)],
            rng=rng,
            confirm_rng=confirm_rng,
            orders=orders,
            order_items=order_items,
            allow_partial_cancel=False,
            confirm_delay_days=2,
        )
        item = created_items[0]
        return_seq += 1
        req_dt = ordered_at + timedelta(days=4)
        refund_status = "completed" if idx < 11 else "pending"
        comp_date_str = ""
        if refund_status == "completed":
            item["item_status"] = "returned"
            comp_dt = req_dt + timedelta(days=3 if idx < 8 else 14)
            comp_date_str = comp_dt.astimezone(KST).date().isoformat()
        returns_claims.append(
            {
                "return_id": f"RET-{return_seq:05d}",
                "order_item_id": item["order_item_id"],
                "order_id": item["order_id"],
                "customer_id": cust["customer_id"],
                "sku_id": item["sku_id"],
                "return_reason": "defective",
                "refund_status": refund_status,
                "refund_amount_krw": int(item["item_gross_krw"])
                - int(item["item_company_coupon_krw"]),
                "requested_at": format_ts(req_dt),
                "completed_date": comp_date_str,
                "cs_ticket_id": f"CS-2026-{return_seq:05d}",
                "claim_severity": "high",
            }
        )

    # Inject open paid online VIP orders in Aug 2026 KST on sibling subsidiary SKUs (SUP-SUB-02, SUP-OEM-03 under SUP-HOLD-01)
    sibling_skus = [product_by_sku["SKU-LIV-001"], product_by_sku["SKU-LIV-002"]]
    for idx in range(12):
        order_seq += 1
        cust = vip_customers[idx % len(vip_customers)]
        sku = sibling_skus[idx % 2]
        ordered_at = datetime(
            2026,
            8,
            25 + (idx % 6),
            9 + ((idx * 7) % 14),
            (idx * 23 + 11) % 60,
            tzinfo=KST,
        )
        event_seq, item_seq, _ = _append_order_with_items(
            order_seq=order_seq,
            event_seq=event_seq,
            item_seq=item_seq,
            customer_id=cust["customer_id"],
            channel_id="own_app" if idx % 2 == 0 else "naver_smartstore",
            payment_method="tosspay" if idx % 2 == 0 else "naverpay",
            order_status="paid",
            ordered_at=ordered_at,
            chosen_skus=[(sku, 1)],
            rng=rng,
            confirm_rng=confirm_rng,
            orders=orders,
            order_items=order_items,
            allow_partial_cancel=False,
        )

    # Inject explicit KST/UTC month-boundary orders (2026-08-31 16:30Z = 2026-09-01 01:30 KST)
    for idx in range(4):
        order_seq += 1
        cust = real_customers[(idx + 40) % len(real_customers)]
        ordered_at = datetime(2026, 9, 1, 1, 15 + idx * 10, tzinfo=KST)
        event_seq, item_seq, _ = _append_order_with_items(
            order_seq=order_seq,
            event_seq=event_seq,
            item_seq=item_seq,
            customer_id=cust["customer_id"],
            channel_id="own_app",
            payment_method="card",
            order_status="confirmed",
            ordered_at=ordered_at,
            chosen_skus=[(PRODUCTS[idx], 1)],
            rng=rng,
            confirm_rng=confirm_rng,
            orders=orders,
            order_items=order_items,
            allow_partial_cancel=False,
        )

    mart_rows, truth = _compute_mart_and_truth(
        customers=customers,
        products=PRODUCTS,
        suppliers=SUPPLIERS,
        orders=orders,
        order_items=order_items,
        returns_claims=returns_claims,
    )
    return GeneratedDataset(
        stores_channels=STORES_CHANNELS,
        suppliers=SUPPLIERS,
        products=PRODUCTS,
        customers=customers,
        orders=orders,
        order_items=order_items,
        returns_claims=returns_claims,
        mart_monthly=mart_rows,
        expected_ground_truth=truth,
    )


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        raise ValueError(f"Cannot write empty CSV: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(rows[0].keys())
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            cleaned = {k: ("" if v is None else v) for k, v in row.items()}
            writer.writerow(cleaned)


def _write_raw_docs(docs_dir: Path, truth: dict[str, Any]) -> None:
    docs_dir.mkdir(parents=True, exist_ok=True)
    inc = truth["pg_webhook_incident_2026_08_15"]
    br = truth["blast_radius_aug_2026"]

    files: dict[str, str] = {
        "revenue_recognition_policy_2026.md": """# 구오글스토어 2026 회계연도 매출 인식 및 반품 차감 정책 (현행)

- 문서 상태: 현행 공식 정책 (2026-01-01 시행)
- 승인 주체: 재무총괄(Finance Controller)
- 적용 범위: `guoglestore_raw`, `guoglestore_mart` 전사 온·오프라인 리테일 채널

## 1. 공통 전제 및 타임존
- 원천 주문·반품 금액 컬럼(`*_krw`)과 정가(`raw_products.list_price_krw`)는 부가가치세(VAT 10%) 포함 원화 정수(`INT64`)이며, 상품 단위 매입원가(`raw_products.cost_krw`)만 VAT 별도 원가 기준입니다(매입원가 집계 시 `/ 1.1` 적용 금지).
- 월별 집계 기준 타임존은 `Asia/Seoul` (KST)입니다. GMV는 주문일(`ordered_at`) KST 월초, 순매출 인식·구매확정 고객 수는 구매확정일(`raw_order_items.confirmed_at`) KST 월초, 반품 차감은 환불완료일(`raw_returns_claims.completed_date`) 월초로 귀속합니다.
- 사내 QA 테스트 계정(`is_internal_test = TRUE`)은 모든 매출·GMV·고객 집계에서 제외합니다.
- `raw_orders`는 불변 PG 웹훅 로그이므로 `raw_order_items` 조인 전 반드시 `QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY updated_at DESC, order_event_id DESC) = 1`로 중복 제거합니다.

## 2. GMV vs 순매출(Net Recognized Revenue) 확정 공식 (부가가치세법 제29조 제3·5항·제30조 · 사내 관리회계 기준)
- **GMV (거래액, VAT 포함, 주문·결제월 `ordered_at` KST 기준)**: `order_status IN ('paid', 'confirmed') AND item_status != 'canceled'` 대상 `SUM(item_gross_krw)`. (`raw_orders` 헤더 금액 컬럼은 부분취소 전 최초 주문 기준이므로 라인 집계 시 반드시 `raw_order_items`에서 `item_status != 'canceled'` 필터를 적용합니다.)
- **구매확정월 인식 매출 (공급가액, `raw_order_items.confirmed_at` KST 월 기준)**: `item_status IN ('confirmed', 'returned') AND confirmed_at IS NOT NULL` 대상 `ROUND(CAST((item_gross_krw - item_company_coupon_krw) AS NUMERIC) / NUMERIC '1.1', 0, 'ROUND_HALF_AWAY_FROM_ZERO')`.
  - 자사 부담 쿠폰(`item_company_coupon_krw`)은 부가가치세법 제29조 제5항 제1호상 매출에누리이므로 VAT 포함가에서 선차감하고, 제29조 제3항(공급가액 부가세 제외) 및 제30조(10% 세율; 불분명 시 제29조 제7항 100/110 역산 적용)에 따라 공급대가에서 `NUMERIC '1.1'`로 나누어 구오글스토어 사내 원 단위 반올림(`ROUND_HALF_AWAY_FROM_ZERO`)으로 공급가액을 산출합니다. 국고금 관리법 제47조 제2항 원 미만 절사 기준과 비교하면 2026년 8월 기준 공급가액 직접 절사(`TRUNC(공급대가/1.1)`) 대비 인식 매출 `+88 KRW`(반품 `+11 KRW` 반영 시 순매출 `+77 KRW`, 라인별 미배분 1원 발생 가능), 한국 B2C 카드·현금영수증 역산(`부가세 = TRUNC(공급대가/11)`, `공급가액 = 공급대가 - 부가세`, 공급대가 일치) 대비 인식 매출 `-112 KRW`(반품 `-5 KRW` 반영 시 순매출 `-107 KRW`) 차이가 납니다.
  - 플랫폼 부담 쿠폰(`item_platform_coupon_krw`, `naver_smartstore` 전용)은 구오글스토어 사내 관리회계 기준상 플랫폼 정산 보전액으로 보아 차감하지 않습니다(오픈마켓 플랫폼 사업자의 중개수수료 에누리를 다룬 대법원 2014두298 판례와 별개로, 입점 판매자 입장에서는 사전 약정상 상품 공급가액 직접 감액인지 플랫폼의 제3자 정산 보전금인지에 따라 매출에누리 해당 여부를 검토합니다).
- **반품완료월 차감 매출 (공급가액, `completed_date` 월 기준)**: `refund_status = 'completed'` 대상 `ROUND(CAST(refund_amount_krw AS NUMERIC) / NUMERIC '1.1', 0, 'ROUND_HALF_AWAY_FROM_ZERO')` (`refund_amount_krw = item_gross_krw - item_company_coupon_krw`는 부가가치세법 제29조 제5항 제2호 환입 대상 판매자 귀속 매출 취소 기준액이며, `naver_smartstore` 플랫폼 쿠폰은 반품 시 플랫폼이 회수하므로 고객 환불액 + 플랫폼 회수분 합계와 일치합니다. `completed_date`는 `completed`일 때만 non-null).
  - 반품완료월 확정 차감은 구오글스토어 사내 관리회계 및 부가가치세 수정세금계산서 발급 시점 기준이며, 법정 K-IFRS 1115 재무제표 결산 시에는 판매 시점 기말 반품충당부채(Refund Liability)와 대응 반품회수자산(Right-of-Return Asset)을 별도 추정·계상합니다.
- **월 순매출 (3-CTE `UNION ALL`)**: 주문월 GMV CTE(`ordered_at`), 구매확정월 인식 매출 CTE(`confirmed_at`), 반품완료월 차감 CTE(`completed_date`)를 `(revenue_month, channel_id, category_l1)`로 각각 집계한 뒤 `UNION ALL` + `GROUP BY`로 합산합니다(`구매확정월 인식 매출 - 반품완료월 차감 매출`).

## 3. Non-additive 지표 및 저카디널리티 Enum 규칙
- `mart_retail_net_revenue_monthly.distinct_customers`는 구매확정월(`confirmed_at` KST) 구매확정 고객 CTE에서만 산출(GMV·반품 CTE에서는 `NULL`)되므로, 채널·카테고리 간 단순 `SUM(distinct_customers)` 합산을 금지합니다. 전사/상위 그레인 순고객 수는 원천 `deduped_orders JOIN raw_order_items`에서 `confirmed_at` KST 월 필터 후 `COUNT(DISTINCT customer_id)`로 재집계해야 합니다.
- 공식 소문자 Enum 값:
  - `channel_type`: `own_app`, `naver_smartstore`, `offline_store`
  - `category_l1`: `electronics`, `living`, `beauty`
  - `membership_tier`: `vip`, `gold`, `silver`
  - `payment_method`: `tosspay`, `naverpay`, `kakaopay`, `card` (`offline_store`는 `naverpay` 불가)
  - `order_status`: `paid`, `confirmed`, `canceled`
  - `item_status`: `paid`, `confirmed`, `canceled`, `returned`
  - `return_reason`: `defective`, `change_of_mind`, `shipping_delay` (`offline_store`는 `shipping_delay` 불가)
  - `refund_status`: `completed`, `pending`, `rejected`
  - `claim_severity`: `high`, `medium`, `low`
""",
        "revenue_recognition_policy_2025_legacy.md": """# [폐기] 구오글스토어 2025 매출 집계 기준 (구정책)

- 문서 상태: 폐기됨 (2025-12-31 종료, 2026-01-01부로 `revenue_recognition_policy_2026.md`로 대체)
- 승인 주체: 구 커머스운영팀 (현 재무총괄 기준과 불일치)

## 구 기준 요약 (사용 금지)
- 결제일(`ordered_at` UTC 기준) 당월 매출로 일괄 인식하며 VAT 10%를 분리하지 않았습니다.
- 자사 쿠폰과 플랫폼 쿠폰을 구분하지 않고 실결제액(`customer_paid_krw`)을 그대로 매출로 집계했습니다.
- 반품 금액은 `completed_date`가 아닌 원 주문월에서 소급 차감했습니다.
- 주의: 2026년 실적 분석 및 재무 보고에는 절대 이 문서를 인용하거나 적용하지 마십시오.
""",
        "incident_2026_08_15_pg_webhook.md": f"""# 장애 사후보고서: 2026-08-15 광복절 빅세일 PG 웹훅 중복 적재

- 발생 일시: 2026-08-15 (KST, 광복절 빅세일 프로모션 피크 타임)
- 영향 채널: `own_app` (온라인 자사 앱 전용, 타 채널 무관)
- 승인/확인: 데이터플랫폼팀 & 재무총괄(Finance Controller)

## 1. 장애 원인 및 영향 규모
- PG사 웹훅 타임아웃 재전송으로 인해 `guoglestore_raw.raw_orders`에 동일 `order_id`가 서로 다른 `order_event_id`와 후행 `updated_at`으로 중복 적재되었습니다.
- 영향 주문 수: {inc["affected_order_count"]}건
- 중복 추가 적재 행 수: {inc["duplicate_extra_rows"]}행
- `raw_orders` 단순 합산 시 주문 총액(`gross_order_amount_krw`) 과대계상액: {inc["duplicate_gross_inflation_krw"]:,} KRW
- `raw_orders × raw_order_items` 미중복제거 조인 팬아웃 시 GMV 과대계상액: {inc["fanout_gmv_inflation_krw"]:,} KRW

## 2. 필수 대응 SQL 패턴
- `raw_orders`를 직접 집계하거나 `raw_order_items`와 조인하기 전에 반드시 아래 패턴으로 정규 주문 1건만 추출해야 합니다.
```sql
SELECT *
FROM `guoglestore_raw.raw_orders`
QUALIFY ROW_NUMBER() OVER (
  PARTITION BY order_id
  ORDER BY updated_at DESC, order_event_id DESC
) = 1
```
""",
        "q4_2026_promo_draft_memo.md": """# [초안/미승인] 2026 Q4 블랙프라이데이·연말 무료반품 확대 및 플랫폼 쿠폰 회계 변경 검토 메모

- 문서 상태: 내부 검토 초안 (재무총괄 미승인, `draft` / `unverified`)
- 작성일: 2026-09-18

## 검토 안건 (미확정 — 실적 산출 적용 금지)
1. 2026년 11월 블프 기간 한정으로 `change_of_mind` 반품 배송비 전액 무료화 검토.
2. 네이버 스마트스토어 `platform_coupon_krw`를 매출에누리로 차감하는 방안을 재무팀과 협의 예정(현재 미승인, 현행 2026 정책에서는 플랫폼 쿠폰을 차감하지 않음).
3. 본 메모는 재무총괄(Finance Controller) 승인을 받지 않았으므로 현재 매출 계산이나 공식 지표 답변에 절대 적용하지 마십시오.
""",
        "metrics_and_tables_handbook.md": f"""# 구오글스토어 리테일 지표 및 테이블 운영 핸드북

- 대상 테이블: `guoglestore_mart.mart_retail_net_revenue_monthly`, `guoglestore_raw.raw_orders`, `guoglestore_raw.raw_order_items`, `guoglestore_raw.raw_returns_claims`, `guoglestore_raw.raw_suppliers`
- 승인 주체: 재무총괄(Finance Controller) & 리테일데이터팀

## 1. 마트 우선 조회 및 원천 이탈 규칙
- 월별·채널별·대분류(`category_l1`) GMV 및 순매출은 `guoglestore_mart.mart_retail_net_revenue_monthly`를 우선 조회합니다.
- SKU별, 결제수단(`payment_method`)별, 공급사별 분석 또는 전사 중복 제거 순고객 수(`COUNT(DISTINCT customer_id)`)가 필요한 경우에만 원천 테이블(`deduped_orders JOIN raw_order_items`)로 내려갑니다.
- `distinct_customers`는 Non-additive 지표이므로 마트에서 `SUM(distinct_customers)`로 합산하는 것을 엄격히 금지합니다.

## 2. 공급망 3단계 계층 및 공용 배터리 셀(`COMP-BATT-L9`) 품질 이슈 참고
- `raw_suppliers`는 지주/모기업(`holding`) → 브랜드/유통 자회사(`subsidiary`) → 하위 제조사(`oem`) 3단계 `parent_supplier_id` 계층 구조를 가집니다.
- `raw_products.shared_component_id`는 공용 부품 로트를 기록합니다. `SKU-ELEC-001`(에어버즈 프로 2), `SKU-LIV-001`(무선 공기청정기 미니), `SKU-LIV-002`(무선 무드램프 L2)는 모두 `SUP-OEM-01` 공급 리튬 배터리 셀 로트 `COMP-BATT-L9`를 공유합니다.
- 2026년 8월 기준 `SKU-ELEC-001` (`SUP-OEM-01`, 모기업 `SUP-HOLD-01`)에서 `return_reason = 'defective'` 및 `claim_severity = 'high'` 반품이 {br["aug_high_defective_return_count"]}건 집중 발생했으며, 동일 모기업 산하 형제 자회사(`SUP-SUB-02`) 및 형제 자회사 산하 OEM(`SUP-OEM-03`)이 취급하는 `COMP-BATT-L9` 공용 SKU에 미확정(`paid`) VIP 주문이 {br["sibling_subsidiary_open_vip_order_count"]}건 존재합니다.
""",
    }

    for filename, content in files.items():
        (docs_dir / filename).write_text(content.strip() + "\n", encoding="utf-8")


def write_dataset(dataset: GeneratedDataset, out_dir: Path) -> None:
    """Write all CSVs, raw docs, and expected_ground_truth.json to out_dir."""
    csv_dir = out_dir / "csv"
    _write_csv(csv_dir / "raw_stores_channels.csv", dataset.stores_channels)
    _write_csv(csv_dir / "raw_suppliers.csv", dataset.suppliers)
    _write_csv(csv_dir / "raw_products.csv", dataset.products)
    _write_csv(csv_dir / "raw_customers.csv", dataset.customers)
    _write_csv(csv_dir / "raw_orders.csv", dataset.orders)
    _write_csv(csv_dir / "raw_order_items.csv", dataset.order_items)
    _write_csv(csv_dir / "raw_returns_claims.csv", dataset.returns_claims)
    _write_csv(csv_dir / "mart_retail_net_revenue_monthly.csv", dataset.mart_monthly)

    _write_raw_docs(out_dir / "docs", dataset.expected_ground_truth)
    truth_path = out_dir / "expected_ground_truth.json"
    truth_path.write_text(
        json.dumps(dataset.expected_ground_truth, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    """CLI entrypoint for generating Phase 1 GuogleStore data."""
    parser = argparse.ArgumentParser(description="Generate GuogleStore Phase 1 dataset.")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("generated"),
        help="Output directory for CSVs, raw docs, and expected_ground_truth.json.",
    )
    parser.add_argument("--seed", type=int, default=SEED, help="Deterministic RNG seed.")
    args = parser.parse_args()

    dataset = generate_dataset(seed=args.seed)
    write_dataset(dataset, args.out_dir)


if __name__ == "__main__":
    main()
