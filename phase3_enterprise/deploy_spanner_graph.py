"""Idempotent CSV loader and live ISO GQL verifier for Cloud Spanner Graph."""

from __future__ import annotations

import argparse
import csv
import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any

from google.cloud import spanner

from phase3_enterprise.local_graph_engine import DEFAULT_CSV_DIR, _dedupe_orders, _parse_bool

REPO_ROOT = Path(__file__).resolve().parent.parent
PHASE3_DIR = REPO_ROOT / "phase3_enterprise"
DEFAULT_GQL_PATH = PHASE3_DIR / "spanner_blast_radius.gql"

DEFAULT_SPANNER_INSTANCE_ID = "guoglestore-graph"
DEFAULT_SPANNER_DATABASE_ID = "guoglestore"
BATCH_ROW_LIMIT = 500

COMPONENT_METADATA: dict[str, tuple[str, str, str]] = {
    "COMP-BATT-L9": ("Lithium-Ion Battery Cell L9", "SUP-OEM-01", "LOT-2026-08-L9"),
    "COMP-GAN-100": ("GaN Power Module 100W", "SUP-OEM-01", "LOT-2026-08-GAN100"),
    "COMP-OLED-S3": ("AMOLED Display Panel S3", "SUP-OEM-02", "LOT-2026-08-OLED"),
    "COMP-SW-K1": ("Tactile Switch Array K1", "SUP-SUB-01", "LOT-2026-08-SWK1"),
}


def _parse_optional_timestamp(raw: str) -> datetime | None:
    cleaned = raw.strip()
    return _parse_timestamp(cleaned) if cleaned else None


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        raise FileNotFoundError(f"Required CSV not found: {path}")
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _parse_timestamp(raw: str) -> datetime:
    return datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))


def _parse_optional_date(raw: str) -> date | None:
    cleaned = raw.strip()
    return date.fromisoformat(cleaned) if cleaned else None


def _upsert_in_batches(
    database: Any,
    table: str,
    columns: list[str],
    values: list[list[Any]],
    batch_size: int = BATCH_ROW_LIMIT,
) -> int:
    if not values:
        return 0
    for start in range(0, len(values), batch_size):
        chunk = values[start : start + batch_size]
        with database.batch() as batch:
            batch.insert_or_update(table=table, columns=columns, values=chunk)
    return len(values)


def _topological_sort_suppliers(raw_suppliers: list[dict[str, str]]) -> list[dict[str, str]]:
    """Order suppliers breadth-first from roots so parent rows always precede children across batches."""
    by_id: dict[str, dict[str, str]] = {r["supplier_id"].strip(): r for r in raw_suppliers}
    children: dict[str, list[str]] = {}
    roots: list[str] = []
    for sid, row in sorted(by_id.items()):
        parent_id = row["parent_supplier_id"].strip()
        if not parent_id or parent_id not in by_id:
            roots.append(sid)
        else:
            children.setdefault(parent_id, []).append(sid)

    ordered: list[dict[str, str]] = []
    visited: set[str] = set()
    queue = list(roots)
    while queue:
        curr = queue.pop(0)
        if curr in visited:
            continue
        visited.add(curr)
        ordered.append(by_id[curr])
        for child_id in sorted(children.get(curr, [])):
            if child_id not in visited:
                queue.append(child_id)
    for sid in sorted(by_id):
        if sid not in visited:
            ordered.append(by_id[sid])
    return ordered


def build_spanner_table_rows(csv_dir: Path = DEFAULT_CSV_DIR) -> dict[str, tuple[list[str], list[list[Any]]]]:
    """Transform Phase 1 CSVs into FK-ordered Spanner table payloads."""
    raw_suppliers = _read_csv_rows(csv_dir / "raw_suppliers.csv")
    suppliers_sorted = _topological_sort_suppliers(raw_suppliers)
    supplier_rows: list[list[Any]] = []
    hierarchy_rows: list[list[Any]] = []
    for row in suppliers_sorted:
        parent_id = row["parent_supplier_id"].strip() or None
        supplier_rows.append(
            [
                row["supplier_id"].strip(),
                parent_id,
                row["supplier_name"].strip(),
                row["owner_md"].strip(),
                row["tier"].strip(),
            ]
        )
        if parent_id is not None:
            hierarchy_rows.append([row["supplier_id"].strip(), parent_id])

    raw_products = _read_csv_rows(csv_dir / "raw_products.csv")
    component_first_supplier: dict[str, str] = {}
    product_rows: list[list[Any]] = []
    product_component_rows: list[list[Any]] = []
    for row in raw_products:
        raw_comp = row.get("shared_component_id", "").strip()
        comp_ids = [c.strip() for c in raw_comp.split(",") if c.strip() and c.strip() != "COMP-NONE"]
        sup_id = row["supplier_id"].strip()
        sku_id = row["sku_id"].strip()
        product_rows.append(
            [
                sku_id,
                sup_id,
                row["product_name"].strip(),
                row["category_l1"].strip(),
                row["category_l2"].strip(),
                int(row["list_price_krw"]),
                int(row["cost_krw"]),
            ]
        )
        for comp_id in comp_ids:
            component_first_supplier.setdefault(comp_id, sup_id)
            product_component_rows.append([sku_id, comp_id, "primary_bom"])

    component_rows: list[list[Any]] = []
    for comp_id in sorted(component_first_supplier):
        if comp_id in COMPONENT_METADATA:
            comp_name, comp_sup, lot_code = COMPONENT_METADATA[comp_id]
        else:
            comp_name = comp_id
            comp_sup = component_first_supplier[comp_id]
            lot_code = f"LOT-{comp_id}"
        component_rows.append([comp_id, comp_name, comp_sup, lot_code])

    customer_rows = [
        [
            row["customer_id"].strip(),
            row["membership_tier"].strip(),
            row["region"].strip(),
            _parse_bool(row["is_internal_test"]),
            _parse_timestamp(row["joined_at"]),
        ]
        for row in _read_csv_rows(csv_dir / "raw_customers.csv")
    ]

    deduped_orders = _dedupe_orders(_read_csv_rows(csv_dir / "raw_orders.csv"))
    order_rows = [
        [
            row["order_id"].strip(),
            row["customer_id"].strip(),
            row["channel_id"].strip(),
            row["payment_method"].strip(),
            row["order_status"].strip(),
            int(row["gross_order_amount_krw"]),
            int(row["company_coupon_krw"]),
            int(row["platform_coupon_krw"]),
            int(row["customer_paid_krw"]),
            _parse_timestamp(row["ordered_at"]),
            _parse_timestamp(row["updated_at"]),
        ]
        for row in deduped_orders
    ]

    order_item_rows = [
        [
            row["order_item_id"].strip(),
            row["order_id"].strip(),
            row["sku_id"].strip(),
            int(row["quantity"]),
            int(row["unit_price_krw"]),
            int(row["item_gross_krw"]),
            int(row["item_company_coupon_krw"]),
            int(row["item_platform_coupon_krw"]),
            row["item_status"].strip(),
            _parse_optional_timestamp(row.get("confirmed_at", "")),
        ]
        for row in _read_csv_rows(csv_dir / "raw_order_items.csv")
    ]

    return_rows = [
        [
            row["return_id"].strip(),
            row["order_item_id"].strip(),
            row["order_id"].strip(),
            row["customer_id"].strip(),
            row["sku_id"].strip(),
            row["return_reason"].strip(),
            row["refund_status"].strip(),
            int(row["refund_amount_krw"]),
            _parse_timestamp(row["requested_at"]),
            _parse_optional_date(row["completed_date"]),
            row["cs_ticket_id"].strip(),
            row["claim_severity"].strip(),
        ]
        for row in _read_csv_rows(csv_dir / "raw_returns_claims.csv")
    ]

    return {
        "Suppliers": (
            ["supplier_id", "parent_supplier_id", "supplier_name", "owner_md", "tier"],
            supplier_rows,
        ),
        "SupplierHierarchy": (
            ["child_supplier_id", "parent_supplier_id"],
            hierarchy_rows,
        ),
        "SharedComponents": (
            ["component_id", "component_name", "supplier_id", "lot_code"],
            component_rows,
        ),
        "Products": (
            [
                "sku_id",
                "supplier_id",
                "product_name",
                "category_l1",
                "category_l2",
                "list_price_krw",
                "cost_krw",
            ],
            product_rows,
        ),
        "ProductComponents": (
            ["sku_id", "component_id", "component_role"],
            product_component_rows,
        ),
        "Customers": (
            ["customer_id", "membership_tier", "region", "is_internal_test", "joined_at"],
            customer_rows,
        ),
        "Orders": (
            [
                "order_id",
                "customer_id",
                "channel_id",
                "payment_method",
                "order_status",
                "gross_order_amount_krw",
                "company_coupon_krw",
                "platform_coupon_krw",
                "customer_paid_krw",
                "ordered_at",
                "updated_at",
            ],
            order_rows,
        ),
        "OrderItems": (
            [
                "order_item_id",
                "order_id",
                "sku_id",
                "quantity",
                "unit_price_krw",
                "item_gross_krw",
                "item_company_coupon_krw",
                "item_platform_coupon_krw",
                "item_status",
                "confirmed_at",
            ],
            order_item_rows,
        ),
        "ReturnsClaims": (
            [
                "return_id",
                "order_item_id",
                "order_id",
                "customer_id",
                "sku_id",
                "return_reason",
                "refund_status",
                "refund_amount_krw",
                "requested_at",
                "completed_date",
                "cs_ticket_id",
                "claim_severity",
            ],
            return_rows,
        ),
    }


def load_csvs_to_spanner(database: Any, csv_dir: Path = DEFAULT_CSV_DIR) -> dict[str, int]:
    """Idempotently upsert all graph node/edge tables into Spanner in FK order."""
    table_payloads = build_spanner_table_rows(csv_dir)
    counts: dict[str, int] = {}
    for table, (columns, values) in table_payloads.items():
        counts[table] = _upsert_in_batches(database, table, columns, values)
    return counts


def execute_blast_radius_gql(
    database: Any,
    gql_path: Path = DEFAULT_GQL_PATH,
    *,
    kst_month: str = "2026-08",
) -> list[dict[str, Any]]:
    """Execute parameterized spanner_blast_radius.gql directly against live Cloud Spanner."""
    from google.cloud.spanner_v1 import param_types
    from phase3_enterprise.spanner_live import _kst_month_utc_bounds

    gql = gql_path.read_text(encoding="utf-8")
    start_utc, end_utc = _kst_month_utc_bounds(kst_month)
    with database.snapshot() as snapshot:
        results = snapshot.execute_sql(
            gql,
            params={"start_utc": start_utc, "end_utc": end_utc},
            param_types={
                "start_utc": param_types.TIMESTAMP,
                "end_utc": param_types.TIMESTAMP,
            },
        )
        rows = list(results)
        field_names = [field.name for field in results.metadata.row_type.fields]
    return [dict(zip(field_names, row, strict=True)) for row in rows]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Load GuogleStore CSVs into live Cloud Spanner Graph and verify ISO GQL."
    )
    parser.add_argument(
        "--project",
        default=os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
        help="GCP project ID (defaults to GOOGLE_CLOUD_PROJECT).",
    )
    parser.add_argument(
        "--instance",
        default=os.environ.get("SPANNER_INSTANCE_ID", "").strip() or DEFAULT_SPANNER_INSTANCE_ID,
        help="Cloud Spanner instance ID.",
    )
    parser.add_argument(
        "--database",
        default=os.environ.get("SPANNER_DATABASE_ID", "").strip() or DEFAULT_SPANNER_DATABASE_ID,
        help="Cloud Spanner database ID.",
    )
    parser.add_argument(
        "--csv-dir",
        type=Path,
        default=DEFAULT_CSV_DIR,
        help="Directory containing Phase 1 CSV files.",
    )
    parser.add_argument(
        "--gql-path",
        type=Path,
        default=DEFAULT_GQL_PATH,
        help="Path to spanner_blast_radius.gql.",
    )
    args = parser.parse_args()

    if not args.project.strip():
        raise ValueError("GCP project ID is required (--project or GOOGLE_CLOUD_PROJECT).")

    client = spanner.Client(project=args.project.strip())
    instance = client.instance(args.instance.strip())
    database = instance.database(args.database.strip())

    upserted = load_csvs_to_spanner(database, csv_dir=args.csv_dir)
    gql_rows = execute_blast_radius_gql(database, gql_path=args.gql_path)
    print(
        json.dumps(
            {
                "project": args.project.strip(),
                "instance": args.instance.strip(),
                "database": args.database.strip(),
                "upserted_rows": upserted,
                "blast_radius_gql_rows": gql_rows,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
