"""Zero-billing invariant tests for Phase 1 data, AGENTS schema, and OKF v0.3 bundle."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from phase1_data.generate_data import (
    KST,
    OFFLINE_CHANNEL_IDS,
    SEED,
    generate_dataset,
    round_vat_supply,
    write_dataset,
)
from phase1_data.sync_agents_schema import build_agents_records, export_agents_jsonl
from phase1_data.validate_okf import validate_okf_bundle

REPO_ROOT = Path(__file__).resolve().parent.parent
OKF_BUNDLE_DIR = REPO_ROOT / "okf_bundle"


def test_deterministic_generation_and_header_item_proration() -> None:
    ds1 = generate_dataset(SEED)
    ds2 = generate_dataset(SEED)
    assert ds1.expected_ground_truth == ds2.expected_ground_truth

    items_by_order: dict[str, list[dict]] = defaultdict(list)
    for item in ds1.order_items:
        assert item["item_gross_krw"] == item["unit_price_krw"] * item["quantity"]
        items_by_order[item["order_id"]].append(item)

    for order in ds1.orders:
        items = items_by_order[order["order_id"]]
        assert items, f"Order {order['order_id']} has no items"
        assert order["gross_order_amount_krw"] == sum(i["item_gross_krw"] for i in items)
        assert order["company_coupon_krw"] == sum(i["item_company_coupon_krw"] for i in items)
        assert order["platform_coupon_krw"] == sum(i["item_platform_coupon_krw"] for i in items)
        assert (
            order["customer_paid_krw"]
            == order["gross_order_amount_krw"]
            - order["company_coupon_krw"]
            - order["platform_coupon_krw"]
        )


def test_channel_and_return_domain_invariants() -> None:
    ds = generate_dataset(SEED)
    order_events: dict[str, list[dict]] = defaultdict(list)
    order_by_id: dict[str, dict] = {}
    for row in ds.orders:
        order_events[row["order_id"]].append(row)
        order_by_id[row["order_id"]] = row

        if row["platform_coupon_krw"] > 0:
            assert row["channel_id"] == "naver_smartstore"
        if row["channel_id"] in OFFLINE_CHANNEL_IDS:
            assert row["payment_method"] != "naverpay"

    for oid, evts in order_events.items():
        if len(evts) > 1:
            assert evts[0]["channel_id"] == "own_app"
            ordered_evts = sorted(evts, key=lambda r: (r["updated_at"], r["order_event_id"]))
            # All duplicate retry webhooks must fire on 2026-08-15 KST as 'paid'; final event is confirmed.
            for dup_evt in ordered_evts[:-1]:
                dup_upd_kst = datetime.fromisoformat(dup_evt["updated_at"].replace("Z", "+00:00")).astimezone(KST)
                assert dup_upd_kst.date().isoformat() == "2026-08-15", (
                    f"PG duplicate webhook on {oid} landed on {dup_upd_kst.date()}"
                )
                assert dup_evt["order_status"] == "paid"
            assert ordered_evts[-1]["order_status"] == "confirmed"
            kst_day = (
                datetime.fromisoformat(evts[0]["ordered_at"].replace("Z", "+00:00"))
                .astimezone(KST)
                .date()
                .isoformat()
            )
            assert kst_day == "2026-08-15", f"Unexpected PG duplicate date on {oid}: {kst_day}"

    snapshot_cutoff_kst = datetime(2026, 9, 30, 23, 59, 59, tzinfo=KST)
    for order in ds.orders:
        ord_kst = datetime.fromisoformat(order["ordered_at"].replace("Z", "+00:00")).astimezone(KST)
        upd_kst = datetime.fromisoformat(order["updated_at"].replace("Z", "+00:00")).astimezone(KST)
        assert upd_kst <= snapshot_cutoff_kst, f"Order {order['order_id']} updated_at leaked past cutoff: {upd_kst}"
        assert upd_kst >= ord_kst
        if order["channel_id"] in OFFLINE_CHANNEL_IDS:
            assert order["order_status"] != "paid"
            assert 10 <= ord_kst.hour <= 21
            assert upd_kst == ord_kst, f"Offline POS order {order['order_id']} should settle immediately"

    item_by_id = {i["order_item_id"]: i for i in ds.order_items}
    for item in ds.order_items:
        order = order_by_id[item["order_id"]]
        if item["item_platform_coupon_krw"] > 0:
            assert order["channel_id"] == "naver_smartstore"
        if order["channel_id"] in OFFLINE_CHANNEL_IDS and order["order_status"] != "canceled":
            assert item["item_status"] != "canceled"
        if item["item_status"] in ("confirmed", "returned"):
            assert item["confirmed_at"] != ""
            ord_dt = datetime.fromisoformat(order["ordered_at"].replace("Z", "+00:00"))
            conf_dt = datetime.fromisoformat(item["confirmed_at"].replace("Z", "+00:00"))
            upd_dt = datetime.fromisoformat(order["updated_at"].replace("Z", "+00:00"))
            assert conf_dt >= ord_dt
            assert upd_dt >= conf_dt
            if order["channel_id"] in OFFLINE_CHANNEL_IDS:
                assert conf_dt == ord_dt
        else:
            assert item["confirmed_at"] == ""

    # Only recall-affected SKU-LIV-001/SKU-LIV-002 orders remain held in 'paid' in August.
    items_by_oid: dict[str, list[dict]] = defaultdict(list)
    for item in ds.order_items:
        items_by_oid[item["order_id"]].append(item)
    for oid, evts in order_events.items():
        latest = max(evts, key=lambda r: (r["updated_at"], r["order_event_id"]))
        ord_kst = datetime.fromisoformat(latest["ordered_at"].replace("Z", "+00:00")).astimezone(KST)
        if ord_kst.month == 8 and latest["order_status"] == "paid":
            skus = {i["sku_id"] for i in items_by_oid[oid]}
            assert skus <= {"SKU-LIV-001", "SKU-LIV-002"}, (
                f"Non-recalled Aug order {oid} stayed paid past snapshot: {skus}"
            )

    for ret in ds.returns_claims:
        order = order_by_id[ret["order_id"]]
        item = item_by_id[ret["order_item_id"]]
        ord_dt = datetime.fromisoformat(order["ordered_at"].replace("Z", "+00:00"))
        conf_dt = datetime.fromisoformat(item["confirmed_at"].replace("Z", "+00:00"))
        req_dt = datetime.fromisoformat(ret["requested_at"].replace("Z", "+00:00"))
        assert req_dt >= conf_dt >= ord_dt
        if order["channel_id"] in OFFLINE_CHANNEL_IDS:
            assert ret["return_reason"] != "shipping_delay"
            req_kst_hour = req_dt.astimezone(KST).hour
            assert 10 <= req_kst_hour <= 21, (
                f"Offline return {ret['return_id']} requested outside store hours: {req_dt.astimezone(KST)}"
            )
        if ret["refund_status"] == "completed":
            assert ret["completed_date"] != ""
            assert ret["completed_date"] >= req_dt.astimezone(KST).date().isoformat()
        else:
            assert ret["completed_date"] == ""
        assert (
            ret["refund_amount_krw"]
            == item["item_gross_krw"] - item["item_company_coupon_krw"]
        )
        # No stale Jan-Jul pending returns past 2026-09-30 cutoff (E-Commerce Act Art. 18(2)).
        if ret["refund_status"] == "pending":
            req_month = req_dt.astimezone(KST).strftime("%Y-%m")
            assert req_month in {"2026-08", "2026-09"}, (
                f"Stale pending return {ret['return_id']} requested in {req_month}"
            )
            if req_month == "2026-08":
                assert ret["return_reason"] == "defective" and ret["claim_severity"] == "high"

    # Zero recall-window (2026-08-25..31) online SKU-LIV-001/002 shipment leakage.
    for oid, evts in order_events.items():
        latest = max(evts, key=lambda r: (r["updated_at"], r["order_event_id"]))
        ord_kst = datetime.fromisoformat(latest["ordered_at"].replace("Z", "+00:00")).astimezone(KST)
        if (
            latest["channel_id"] not in OFFLINE_CHANNEL_IDS
            and "2026-08-25" <= ord_kst.date().isoformat() <= "2026-08-31"
        ):
            skus = {i["sku_id"] for i in items_by_oid[oid]}
            if skus & {"SKU-LIV-001", "SKU-LIV-002"}:
                assert latest["order_status"] == "paid", (
                    f"Recalled SKU shipped during recall hold window on {oid}"
                )

    # Injected defective & VIP recall-hold cohorts have non-uniform clock timestamps (no synthetic periodicity).
    defective_times = {
        datetime.fromisoformat(order_by_id[f"ORD-2026-{n:05d}"]["ordered_at"].replace("Z", "+00:00"))
        .astimezone(KST)
        .strftime("%H:%M")
        for n in range(870, 886)
        if f"ORD-2026-{n:05d}" in order_by_id
    }
    assert len(defective_times) >= 8


def test_vat_accounting_and_mart_reconciliation() -> None:
    ds = generate_dataset(SEED)
    assert round_vat_supply(110000) == 100000
    assert round_vat_supply(249000) == 226364

    truth = ds.expected_ground_truth
    assert truth["kst_utc_boundary_real_orders"] >= 4
    assert truth["cross_month_confirm_items"] >= 10
    assert truth["pg_webhook_incident_2026_08_15"]["affected_order_count"] == 18
    assert truth["pg_webhook_incident_2026_08_15"]["duplicate_extra_rows"] == 24
    assert truth["pg_webhook_incident_2026_08_15"]["duplicate_gross_inflation_krw"] > 0

    for month, totals in truth["monthly_totals"].items():
        month_rows = [r for r in ds.mart_monthly if r["revenue_month"] == month]
        assert sum(r["gmv_krw"] for r in month_rows) == totals["gmv_krw"]
        assert (
            sum(r["net_recognized_revenue_krw"] for r in month_rows)
            == totals["net_recognized_revenue_krw"]
        )
        assert (
            sum(r["completed_refund_supply_krw"] for r in month_rows)
            == totals["completed_refund_supply_krw"]
        )
        assert sum(r["company_coupon_krw"] for r in month_rows) == totals["company_coupon_krw"]


def test_three_level_supplier_hierarchy_and_blast_radius() -> None:
    ds = generate_dataset(SEED)
    sup_map = {s["supplier_id"]: s for s in ds.suppliers}

    assert sup_map["SUP-OEM-01"]["tier"] == "oem"
    assert sup_map["SUP-OEM-01"]["parent_supplier_id"] == "SUP-SUB-01"
    assert sup_map["SUP-SUB-01"]["tier"] == "subsidiary"
    assert sup_map["SUP-SUB-01"]["parent_supplier_id"] == "SUP-HOLD-01"
    assert sup_map["SUP-HOLD-01"]["tier"] == "holding"
    assert sup_map["SUP-HOLD-01"]["parent_supplier_id"] == ""
    assert sup_map["SUP-SUB-02"]["parent_supplier_id"] == "SUP-HOLD-01"

    assert sup_map["SUP-HOLD-01"]["supplier_name"] == "오르빗홀딩스"
    orbit_ids = {"SUP-HOLD-01", "SUP-SUB-01", "SUP-SUB-02", "SUP-OEM-01", "SUP-OEM-02", "SUP-OEM-03"}
    assert all(sup_map[sid]["supplier_name"].startswith("오르빗") for sid in orbit_ids)

    prod_map = {p["sku_id"]: p for p in ds.products}
    assert prod_map["SKU-ELEC-001"]["shared_component_id"] == "COMP-BATT-L9"
    assert prod_map["SKU-LIV-001"]["shared_component_id"] == "COMP-BATT-L9"
    assert prod_map["SKU-LIV-001"]["product_name"] == "구오글 무선 공기청정기 미니"
    assert prod_map["SKU-LIV-002"]["shared_component_id"] == "COMP-BATT-L9"

    br = ds.expected_ground_truth["blast_radius_aug_2026"]
    assert br["shared_component_id"] == "COMP-BATT-L9"
    assert br["shared_component_affected_sku_ids"] == ["SKU-LIV-001", "SKU-LIV-002"]
    assert br["aug_high_defective_return_count"] >= 16
    assert br["sibling_subsidiary_open_vip_order_count"] >= 8
    assert len(br["sibling_subsidiary_open_vip_customer_ids"]) >= 6


def test_okf_bundle_validation_manifest_and_zero_curation_loss(tmp_path: Path) -> None:
    res = validate_okf_bundle(OKF_BUNDLE_DIR, require_all_tiers=True)
    assert res.errors == []
    assert res.manifest["document_count"] == 10
    assert len(res.manifest["navigation"]) == 5
    assert set(res.manifest["tiers_present"]) == {
        "human-reviewed",
        "machine-confirmed",
        "unverified",
    }
    doc_by_path = {d["path"]: d for d in res.manifest["documents"]}
    assert doc_by_path["policies/revenue-recognition-2026.md"]["trust_tier"] == "human-reviewed"
    assert doc_by_path["policies/revenue-recognition-2026.md"]["lob_scope"] == ["finance"]
    assert doc_by_path["policies/revenue-recognition-2025.md"]["status"] == "deprecated"
    assert doc_by_path["policies/revenue-recognition-2025.md"]["trust_tier"] == "machine-confirmed"
    assert doc_by_path["policies/revenue-recognition-2025.md"]["lob_scope"] == ["finance"]
    assert doc_by_path["tables/mart-retail-net-revenue-monthly.md"]["trust_tier"] == "machine-confirmed"
    assert doc_by_path["tables/mart-retail-net-revenue-monthly.md"]["lob_scope"] == ["finance"]
    assert doc_by_path["tables/raw-orders.md"]["lob_scope"] == ["finance", "ops_md_qa"]
    assert doc_by_path["policies/q4-2026-promo-draft-memo.md"]["status"] == "draft"
    assert doc_by_path["policies/q4-2026-promo-draft-memo.md"]["trust_tier"] == "unverified"
    assert doc_by_path["policies/q4-2026-promo-draft-memo.md"]["lob_scope"] == ["finance"]

    hold_policy = doc_by_path["policies/supply-recall-settlement-hold.md"]
    assert hold_policy["status"] == "stable"
    assert hold_policy["trust_tier"] == "human-reviewed"
    assert hold_policy["verified_by"] == "human:md-ops-lead"
    assert hold_policy["lob_scope"] == ["ops_md_qa", "finance"]

    vip_policy = doc_by_path["policies/vip-compensation-coupon.md"]
    assert vip_policy["status"] == "stable"
    assert vip_policy["trust_tier"] == "human-reviewed"
    assert vip_policy["verified_by"] == "human:cs-ops-lead"
    assert vip_policy["lob_scope"] == ["ops_vip_cs"]

    all_okf_text = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted(OKF_BUNDLE_DIR.rglob("*.md"))
    )
    ds = generate_dataset(SEED)
    expected_krw = f"{ds.expected_ground_truth['pg_webhook_incident_2026_08_15']['duplicate_gross_inflation_krw']:,}"
    for required_token in (
        "재무총괄(Finance Controller)",
        expected_krw,
        "distinct_customers",
        "Asia/Seoul",
        "UNION ALL",
        "own_app",
        "naver_smartstore",
        "offline_store",
        "electronics",
        "living",
        "beauty",
        "tosspay",
        "naverpay",
        "kakaopay",
        "card",
        "defective",
        "change_of_mind",
        "shipping_delay",
        "completed",
        "pending",
        "rejected",
        "high",
        "medium",
        "low",
    ):
        assert required_token in all_okf_text, f"Missing token in OKF bundle: {required_token}"

    # Production-safe default allows single-tier bundle when require_all_tiers=False
    mini = tmp_path / "mini_okf"
    (mini / "policies").mkdir(parents=True)
    (mini / "index.md").write_text(
        """---
okf_version: "0.3"
title: "Mini Index"
---
# Mini
""",
        encoding="utf-8",
    )
    (mini / "log.md").write_text(
        """# Log
## 2026-09-20
- Initial
""",
        encoding="utf-8",
    )
    (mini / "policies" / "sample.md").write_text(
        """---
title: "Sample Policy"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T00:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-09-20T01:00:00Z"
  by: "human:finance-controller"
lob_scope: ["finance"]
---
# Sample
""",
        encoding="utf-8",
    )
    assert validate_okf_bundle(mini, require_all_tiers=False).errors == []
    assert len(validate_okf_bundle(mini, require_all_tiers=True).errors) == 1


def test_okf_validator_rejects_broken_footnote_and_bad_log_order(tmp_path: Path) -> None:
    bad = tmp_path / "bad_okf"
    (bad / "policies").mkdir(parents=True)
    (bad / "index.md").write_text(
        """---
okf_version: "0.3"
title: "Bad Index"
---
# Bad
""",
        encoding="utf-8",
    )
    (bad / "log.md").write_text(
        """# Bad Log
## 2026-01-01
- Older
## 2026-09-20
- Newer
""",
        encoding="utf-8",
    )
    (bad / "policies" / "broken.md").write_text(
        """---
okf_version: "0.3"
title: "Broken Policy"
status: "deprecated"
stale_after: "2025-12-31"
generated:
  at: "2026-09-20T00:00:00Z"
  by: "agent:okf-curator"
---
Broken footnote[^missing].
""",
        encoding="utf-8",
    )
    res = validate_okf_bundle(bad)
    joined = "\n".join(res.errors)
    assert "okf_version is allowed ONLY in root index.md" in joined
    assert "superseded_by" in joined
    assert "footnote reference" in joined
    assert "newest-first" in joined


def test_agents_schema_dry_run_jsonl_and_write_dataset(tmp_path: Path) -> None:
    out_dir = tmp_path / "agents_jsonl"
    records = build_agents_records(project_id="<PROJECT_ID>")
    export_agents_jsonl(records, out_dir)

    expected_tables = {"ROOT", "SKILL_USE", "DBT_MODEL", "DBT_COLUMN", "DBT_DEPENDENCY"}
    assert {p.stem for p in out_dir.glob("*.jsonl")} == expected_tables

    models = [json.loads(line) for line in (out_dir / "DBT_MODEL.jsonl").read_text(encoding="utf-8").splitlines()]
    columns = [json.loads(line) for line in (out_dir / "DBT_COLUMN.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(models) == 8
    model_ids = {m["unique_id"] for m in models}
    assert sum(1 for uid in model_ids if uid.startswith("source.guoglestore.")) == 7
    assert "model.guoglestore.mart_retail_net_revenue_monthly" in model_ids

    for m in models:
        assert isinstance(m["meta"], dict)
        assert {"owner", "grain", "resource_type", "object_type", "primary_key"} <= set(m["meta"])

    for col in columns:
        assert col["model_unique_id"] in model_ids
    dc_col = next(c for c in columns if c["column_name"] == "distinct_customers")
    assert "Non-additive" in dc_col["description"]
    assert "SUM(distinct_customers)" in dc_col["description"]

    gen_dir = tmp_path / "gen"
    write_dataset(generate_dataset(SEED), gen_dir)
    assert len(list((gen_dir / "csv").glob("*.csv"))) == 8
    assert len(list((gen_dir / "docs").glob("*.md"))) == 5
    assert (gen_dir / "expected_ground_truth.json").is_file()

    # Guard against CLI startup regressions (e.g. missing REPO_ROOT in deploy_gcp.py)
    import subprocess
    import sys

    help_proc = subprocess.run(
        [sys.executable, "phase1_data/deploy_gcp.py", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "--run-dbt" in help_proc.stdout

    # .env.example must leave OKF_ALLOW_LOCAL_FALLBACK empty so sourcing .env does not break live fail-closed
    env_example_lines = Path(".env.example").read_text(encoding="utf-8").splitlines()
    assert "OKF_ALLOW_LOCAL_FALLBACK=" in env_example_lines
    assert "OKF_ALLOW_LOCAL_FALLBACK=1" not in env_example_lines


def test_okf_validator_normalizes_timezone_offsets_to_utc(tmp_path: Path) -> None:
    tz_dir = tmp_path / "tz_okf"
    (tz_dir / "policies").mkdir(parents=True)
    (tz_dir / "index.md").write_text("---\nokf_version: '0.3'\ntitle: 'TZ'\n---\n# TZ\n", encoding="utf-8")
    (tz_dir / "log.md").write_text("# Log\n## 2026-09-20\n- Init\n", encoding="utf-8")
    # 10:00+09:00 == 01:00Z, which is EARLIER than verified.at 02:00Z -> must be human-reviewed!
    (tz_dir / "policies" / "tz.md").write_text(
        """---
title: "TZ Offset Policy"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T10:00:00+09:00"
  by: "agent:okf-curator"
verified:
  at: "2026-09-20T02:00:00Z"
  by: "human:finance-controller"
lob_scope: ["finance"]
---
# TZ Policy
""",
        encoding="utf-8",
    )
    res = validate_okf_bundle(tz_dir)
    assert res.errors == []
    assert res.manifest["documents"][0]["trust_tier"] == "human-reviewed"
