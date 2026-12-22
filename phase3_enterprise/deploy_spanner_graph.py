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
    "COMP-NONE": ("No Shared Component", "SUP-HOLD-01", "LOT-NONE"),
}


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


def build_spanner_table_rows(csv_dir: Path = DEFAULT_CSV_DIR) -> dict[str, tuple[list[str], list[list[Any]]]]:
    """Transform Phase 1 CSVs into FK-ordered Spanner table payloads."""
    raw_suppliers = _read_csv_rows(csv_dir / "raw_suppliers.csv")
    suppliers_sorted = sorted(
        raw_suppliers,
        key=lambda r: (0 if not r["parent_supplier_id"].strip() else 1, r["supplier_id"]),
    )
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
    for row in raw_products:
        comp_id = row.get("shared_component_id", "COMP-NONE").strip() or "COMP-NONE"
        sup_id = row["supplier_id"].strip()
        component_first_supplier.setdefault(comp_id, sup_id)
        product_rows.append(
            [
                row["sku_id"].strip(),
                sup_id,
                row["product_name"].strip(),
                row["category_l1"].strip(),
                row["category_l2"].strip(),
                int(row["list_price_krw"]),
                int(row["cost_krw"]),
                comp_id,
            ]
        )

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
                "shared_component_id",
            ],
            product_rows,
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
) -> list[dict[str, Any]]:
    """Execute spanner_blast_radius.gql directly against live Cloud Spanner."""
    gql = gql_path.read_text(encoding="utf-8")
    with database.snapshot() as snapshot:
        results = snapshot.execute_sql(gql)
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
        default=os.environ.get("SPANNER_INSTANCE_ID", DEFAULT_SPANNER_INSTANCE_ID),
        help="Cloud Spanner instance ID.",
    )
    parser.add_argument(
        "--database",
        default=os.environ.get("SPANNER_DATABASE_ID", DEFAULT_SPANNER_DATABASE_ID),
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
