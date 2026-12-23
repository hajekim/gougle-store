"""Deploy GuogleStore Phase 1 tables, AGENTS schema, docs, and OKF v0.3 bundle to Google Cloud."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from google.cloud import bigquery, storage

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from phase1_data.generate_data import SEED, generate_dataset, write_dataset
from phase1_data.sync_agents_schema import sync_agents_to_bigquery
from phase1_data.validate_okf import validate_okf_bundle

RAW_SCHEMAS: dict[str, list[bigquery.SchemaField]] = {
    "raw_stores_channels": [
        bigquery.SchemaField("channel_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("channel_name", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("channel_type", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("region", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("opened_date", "DATE", mode="REQUIRED"),
    ],
    "raw_suppliers": [
        bigquery.SchemaField("supplier_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("parent_supplier_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("supplier_name", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("owner_md", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("tier", "STRING", mode="REQUIRED"),
    ],
    "raw_products": [
        bigquery.SchemaField("sku_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("supplier_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("product_name", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("category_l1", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("category_l2", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("list_price_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("cost_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("shared_component_id", "STRING", mode="NULLABLE"),
    ],
    "raw_customers": [
        bigquery.SchemaField("customer_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("membership_tier", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("region", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("is_internal_test", "BOOL", mode="REQUIRED"),
        bigquery.SchemaField("joined_at", "TIMESTAMP", mode="REQUIRED"),
    ],
    "raw_orders": [
        bigquery.SchemaField("order_event_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("order_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("customer_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("channel_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("payment_method", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("order_status", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("gross_order_amount_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("company_coupon_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("platform_coupon_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("customer_paid_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("ordered_at", "TIMESTAMP", mode="REQUIRED"),
        bigquery.SchemaField("updated_at", "TIMESTAMP", mode="REQUIRED"),
    ],
    "raw_order_items": [
        bigquery.SchemaField("order_item_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("order_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("sku_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("quantity", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("unit_price_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("item_gross_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("item_company_coupon_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("item_platform_coupon_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("item_status", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("confirmed_at", "TIMESTAMP", mode="NULLABLE"),
    ],
    "raw_returns_claims": [
        bigquery.SchemaField("return_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("order_item_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("order_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("customer_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("sku_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("return_reason", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("refund_status", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("refund_amount_krw", "INT64", mode="REQUIRED"),
        bigquery.SchemaField("requested_at", "TIMESTAMP", mode="REQUIRED"),
        bigquery.SchemaField("completed_date", "DATE", mode="NULLABLE"),
        bigquery.SchemaField("cs_ticket_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("claim_severity", "STRING", mode="REQUIRED"),
    ],
}

MART_SCHEMA: list[bigquery.SchemaField] = [
    bigquery.SchemaField("revenue_month", "DATE", mode="REQUIRED"),
    bigquery.SchemaField("channel_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("category_l1", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("distinct_customers", "INT64", mode="NULLABLE"),
    bigquery.SchemaField("gmv_krw", "INT64", mode="REQUIRED"),
    bigquery.SchemaField("net_recognized_revenue_krw", "INT64", mode="REQUIRED"),
    bigquery.SchemaField("completed_refund_supply_krw", "INT64", mode="REQUIRED"),
    bigquery.SchemaField("company_coupon_krw", "INT64", mode="REQUIRED"),
]


def _load_csv_to_bq(
    client: bigquery.Client,
    csv_path: Path,
    table_id: str,
    schema: list[bigquery.SchemaField],
) -> None:
    job_config = bigquery.LoadJobConfig(
        source_format=bigquery.SourceFormat.CSV,
        skip_leading_rows=1,
        schema=schema,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
    )
    with csv_path.open("rb") as handle:
        job = client.load_table_from_file(handle, table_id, job_config=job_config)
    job.result()


def _upload_gcs_assets(
    bucket_name: str,
    prefix: str,
    project_id: str,
    docs_dir: Path,
    okf_dir: Path,
    manifest: dict[str, Any],
) -> list[str]:
    client = storage.Client(project=project_id)
    bucket = client.bucket(bucket_name)
    uploaded: list[str] = []

    for doc_path in sorted(docs_dir.glob("*.md")):
        blob_name = f"{prefix}/docs/{doc_path.name}"
        bucket.blob(blob_name).upload_from_filename(str(doc_path), content_type="text/markdown")
        uploaded.append(blob_name)

    for okf_path in sorted(okf_dir.rglob("*.md")):
        rel = okf_path.relative_to(okf_dir).as_posix()
        rendered = (
            okf_path.read_text(encoding="utf-8")
            .replace("<PROJECT_ID>", project_id)
            .replace("<BUCKET>", bucket_name)
        )
        blob_name = f"{prefix}/okf_bundle/{rel}"
        bucket.blob(blob_name).upload_from_string(rendered, content_type="text/markdown")
        uploaded.append(blob_name)

    rendered_manifest = (
        json.dumps(manifest, ensure_ascii=False, indent=2)
        .replace("<PROJECT_ID>", project_id)
        .replace("<BUCKET>", bucket_name)
    )
    manifest_blob = f"{prefix}/okf_manifest.json"
    bucket.blob(manifest_blob).upload_from_string(
        rendered_manifest + "\n", content_type="application/json"
    )
    uploaded.append(manifest_blob)
    return uploaded


def _run_live_smoke_tests(
    bq_client: bigquery.Client,
    project_id: str,
    truth: dict[str, Any],
) -> dict[str, Any]:
    row_counts_actual: dict[str, int] = {}
    for table_name in RAW_SCHEMAS:
        row = next(
            bq_client.query(
                f"SELECT COUNT(*) AS cnt FROM `{project_id}.guoglestore_raw.{table_name}`"
            ).result()
        )
        row_counts_actual[table_name] = int(row["cnt"])
        expected = int(truth["row_counts"][table_name])
        if row_counts_actual[table_name] != expected:
            raise AssertionError(
                f"Row count mismatch for {table_name}: got {row_counts_actual[table_name]}, expected {expected}"
            )

    mart_cnt_row = next(
        bq_client.query(
            f"SELECT COUNT(*) AS cnt FROM `{project_id}.guoglestore_mart.mart_retail_net_revenue_monthly`"
        ).result()
    )
    row_counts_actual["mart_retail_net_revenue_monthly"] = int(mart_cnt_row["cnt"])
    if row_counts_actual["mart_retail_net_revenue_monthly"] != int(
        truth["row_counts"]["mart_retail_net_revenue_monthly"]
    ):
        raise AssertionError("Mart row count mismatch.")

    orphan_row = next(
        bq_client.query(
            f"""
            SELECT COUNT(*) AS orphan_cnt
            FROM `{project_id}.AGENTS.DBT_COLUMN` c
            LEFT JOIN `{project_id}.AGENTS.DBT_MODEL` m
              ON c.model_unique_id = m.unique_id
            WHERE m.unique_id IS NULL
            """
        ).result()
    )
    if int(orphan_row["orphan_cnt"]) != 0:
        raise AssertionError(f"Found {orphan_row['orphan_cnt']} orphan columns in AGENTS.DBT_COLUMN.")

    lineage_row = next(
        bq_client.query(
            f"""
            SELECT COUNT(*) AS edge_cnt
            FROM `{project_id}.AGENTS.DBT_DEPENDENCY` d
            INNER JOIN `{project_id}.AGENTS.DBT_MODEL` src
              ON d.model_unique_id = src.unique_id
            INNER JOIN `{project_id}.AGENTS.DBT_MODEL` dep
              ON d.depends_on_unique_id = dep.unique_id
            """
        ).result()
    )
    if int(lineage_row["edge_cnt"]) < 11:
        raise AssertionError(f"Unexpected AGENTS lineage edge count: {lineage_row['edge_cnt']}")

    owner_row = next(
        bq_client.query(
            f"""
            SELECT COUNT(*) AS valid_owners
            FROM `{project_id}.AGENTS.DBT_MODEL`
            WHERE JSON_VALUE(meta, '$.owner') IS NOT NULL
            """
        ).result()
    )
    if int(owner_row["valid_owners"]) != 8:
        raise AssertionError(
            f"Expected 8 native JSON owners in AGENTS.DBT_MODEL, got {owner_row['valid_owners']}"
        )

    gt_sql = f"""
    WITH deduped_orders AS (
      SELECT *
      FROM `{project_id}.guoglestore_raw.raw_orders`
      QUALIFY ROW_NUMBER() OVER (
        PARTITION BY order_id
        ORDER BY updated_at DESC, order_event_id DESC
      ) = 1
    ),
    gmv_order_month_cte AS (
      SELECT
        DATE_TRUNC(DATE(o.ordered_at, 'Asia/Seoul'), MONTH) AS revenue_month,
        o.channel_id,
        p.category_l1,
        SUM(
          CASE
            WHEN o.order_status IN ('paid', 'confirmed') AND i.item_status != 'canceled'
            THEN i.item_gross_krw
            ELSE 0
          END
        ) AS gmv_krw,
        0 AS recognized_supply_krw,
        0 AS completed_refund_supply_krw,
        0 AS company_coupon_krw
      FROM deduped_orders o
      INNER JOIN `{project_id}.guoglestore_raw.raw_customers` c
        ON o.customer_id = c.customer_id
      INNER JOIN `{project_id}.guoglestore_raw.raw_order_items` i
        ON o.order_id = i.order_id
      INNER JOIN `{project_id}.guoglestore_raw.raw_products` p
        ON i.sku_id = p.sku_id
      WHERE c.is_internal_test = FALSE
      GROUP BY 1, 2, 3
    ),
    recognized_confirm_month_cte AS (
      SELECT
        DATE_TRUNC(DATE(i.confirmed_at, 'Asia/Seoul'), MONTH) AS revenue_month,
        o.channel_id,
        p.category_l1,
        0 AS gmv_krw,
        SUM(
          CAST(
            ROUND(
              CAST((i.item_gross_krw - i.item_company_coupon_krw) AS NUMERIC) / NUMERIC '1.1',
              0,
              'ROUND_HALF_AWAY_FROM_ZERO'
            ) AS INT64
          )
        ) AS recognized_supply_krw,
        0 AS completed_refund_supply_krw,
        SUM(i.item_company_coupon_krw) AS company_coupon_krw
      FROM deduped_orders o
      INNER JOIN `{project_id}.guoglestore_raw.raw_customers` c
        ON o.customer_id = c.customer_id
      INNER JOIN `{project_id}.guoglestore_raw.raw_order_items` i
        ON o.order_id = i.order_id
      INNER JOIN `{project_id}.guoglestore_raw.raw_products` p
        ON i.sku_id = p.sku_id
      WHERE c.is_internal_test = FALSE
        AND i.item_status IN ('confirmed', 'returned')
        AND i.confirmed_at IS NOT NULL
      GROUP BY 1, 2, 3
    ),
    refund_month_cte AS (
      SELECT
        DATE_TRUNC(r.completed_date, MONTH) AS revenue_month,
        o.channel_id,
        p.category_l1,
        0 AS gmv_krw,
        0 AS recognized_supply_krw,
        SUM(
          CAST(
            ROUND(
              CAST(r.refund_amount_krw AS NUMERIC) / NUMERIC '1.1',
              0,
              'ROUND_HALF_AWAY_FROM_ZERO'
            ) AS INT64
          )
        ) AS completed_refund_supply_krw,
        0 AS company_coupon_krw
      FROM `{project_id}.guoglestore_raw.raw_returns_claims` r
      INNER JOIN deduped_orders o
        ON r.order_id = o.order_id
      INNER JOIN `{project_id}.guoglestore_raw.raw_customers` c
        ON o.customer_id = c.customer_id
      INNER JOIN `{project_id}.guoglestore_raw.raw_products` p
        ON r.sku_id = p.sku_id
      WHERE r.refund_status = 'completed'
        AND c.is_internal_test = FALSE
      GROUP BY 1, 2, 3
    ),
    combined AS (
      SELECT * FROM gmv_order_month_cte
      UNION ALL
      SELECT * FROM recognized_confirm_month_cte
      UNION ALL
      SELECT * FROM refund_month_cte
    )
    SELECT
      CAST(revenue_month AS STRING) AS revenue_month,
      SUM(gmv_krw) AS gmv_krw,
      SUM(recognized_supply_krw) - SUM(completed_refund_supply_krw) AS net_recognized_revenue_krw,
      SUM(completed_refund_supply_krw) AS completed_refund_supply_krw,
      SUM(company_coupon_krw) AS company_coupon_krw
    FROM combined
    GROUP BY 1
    ORDER BY 1
    """
    bq_monthly = {
        row["revenue_month"]: {
            "gmv_krw": int(row["gmv_krw"]),
            "net_recognized_revenue_krw": int(row["net_recognized_revenue_krw"]),
            "completed_refund_supply_krw": int(row["completed_refund_supply_krw"]),
            "company_coupon_krw": int(row["company_coupon_krw"]),
        }
        for row in bq_client.query(gt_sql).result()
    }
    if bq_monthly != truth["monthly_totals"]:
        raise AssertionError(
            f"Live BigQuery Ground Truth SQL mismatch!\nBQ: {bq_monthly}\nExpected: {truth['monthly_totals']}"
        )

    mart_sql = f"""
    SELECT
      CAST(revenue_month AS STRING) AS revenue_month,
      SUM(gmv_krw) AS gmv_krw,
      SUM(net_recognized_revenue_krw) AS net_recognized_revenue_krw,
      SUM(completed_refund_supply_krw) AS completed_refund_supply_krw,
      SUM(company_coupon_krw) AS company_coupon_krw
    FROM `{project_id}.guoglestore_mart.mart_retail_net_revenue_monthly`
    GROUP BY 1
    ORDER BY 1
    """
    mart_monthly = {
        row["revenue_month"]: {
            "gmv_krw": int(row["gmv_krw"]),
            "net_recognized_revenue_krw": int(row["net_recognized_revenue_krw"]),
            "completed_refund_supply_krw": int(row["completed_refund_supply_krw"]),
            "company_coupon_krw": int(row["company_coupon_krw"]),
        }
        for row in bq_client.query(mart_sql).result()
    }
    if mart_monthly != truth["monthly_totals"]:
        raise AssertionError("Live BigQuery mart totals do not match expected_ground_truth.json.")

    return {
        "row_counts": row_counts_actual,
        "agents_orphan_columns": 0,
        "agents_lineage_edges": int(lineage_row["edge_cnt"]),
        "agents_native_json_owners": int(owner_row["valid_owners"]),
        "ground_truth_months_verified": len(bq_monthly),
    }


def _run_dbt_bigquery_build(project_id: str, bq_location: str) -> None:
    """Materialize guoglestore_mart via isolated dbt-bigquery (avoids google-genai<3 conflict)."""
    repo_root = Path(__file__).resolve().parent.parent
    dbt_dir = repo_root / "dbt_project"
    env = os.environ.copy()
    env["GOOGLE_CLOUD_PROJECT"] = project_id
    env["BQ_LOCATION"] = bq_location
    cmd = [
        "uvx",
        "--from",
        "dbt-core==1.12.8",
        "--with",
        "dbt-bigquery==1.12.5",
        "dbt",
        "build",
        "--project-dir",
        str(dbt_dir),
        "--profiles-dir",
        str(dbt_dir),
        "--target",
        "bigquery",
    ]
    subprocess.run(cmd, cwd=repo_root, env=env, check=True)


def deploy_phase1(
    *,
    project_id: str,
    bucket_name: str,
    prefix: str,
    bq_location: str,
    work_dir: Path,
    okf_dir: Path,
    run_dbt: bool = False,
) -> dict[str, Any]:
    """Generate data, validate OKF, deploy BigQuery/GCS assets, and run live smoke tests."""
    dataset = generate_dataset(seed=SEED)
    write_dataset(dataset, work_dir)

    okf_result = validate_okf_bundle(okf_dir, require_all_tiers=True)
    if okf_result.errors:
        raise ValueError("OKF validation failed:\n" + "\n".join(okf_result.errors))

    manifest_path = work_dir / "okf_manifest.json"
    manifest_path.write_text(
        json.dumps(okf_result.manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    bq_client = bigquery.Client(project=project_id)
    for ds_name in ("guoglestore_raw", "guoglestore_mart"):
        ds = bigquery.Dataset(f"{project_id}.{ds_name}")
        ds.location = bq_location
        bq_client.create_dataset(ds, exists_ok=True)

    csv_dir = work_dir / "csv"
    for table_name, schema in RAW_SCHEMAS.items():
        _load_csv_to_bq(
            bq_client,
            csv_dir / f"{table_name}.csv",
            f"{project_id}.guoglestore_raw.{table_name}",
            schema,
        )

    if run_dbt:
        _run_dbt_bigquery_build(project_id=project_id, bq_location=bq_location)
    else:
        _load_csv_to_bq(
            bq_client,
            csv_dir / "mart_retail_net_revenue_monthly.csv",
            f"{project_id}.guoglestore_mart.mart_retail_net_revenue_monthly",
            MART_SCHEMA,
        )
        dbt_manifest_path = REPO_ROOT / "dbt_project" / "target" / "manifest.json"
        if not dbt_manifest_path.is_file():
            dbt_bin = Path(sys.executable).with_name("dbt")
            if dbt_bin.is_file():
                subprocess.run(
                    [
                        str(dbt_bin),
                        "parse",
                        "--project-dir",
                        str(REPO_ROOT / "dbt_project"),
                        "--profiles-dir",
                        str(REPO_ROOT / "dbt_project"),
                        "--target",
                        "duckdb",
                    ],
                    check=True,
                )
            else:
                raise FileNotFoundError(
                    "dbt_project/target/manifest.json not found on fresh clone. "
                    "Run `dbt build --project-dir dbt_project --profiles-dir dbt_project --target duckdb` "
                    "first or pass `--run-dbt`."
                )

    agents_counts = sync_agents_to_bigquery(project_id=project_id, location=bq_location)
    uploaded_blobs = _upload_gcs_assets(
        bucket_name=bucket_name,
        prefix=prefix,
        project_id=project_id,
        docs_dir=work_dir / "docs",
        okf_dir=okf_dir,
        manifest=okf_result.manifest,
    )
    smoke = _run_live_smoke_tests(bq_client, project_id, dataset.expected_ground_truth)
    return {
        "agents_counts": agents_counts,
        "gcs_uploaded_count": len(uploaded_blobs),
        "smoke_tests": smoke,
    }


def main() -> None:
    """CLI entrypoint for deploying GuogleStore Phase 1 to Google Cloud."""
    parser = argparse.ArgumentParser(description="Deploy GuogleStore Phase 1 to Google Cloud.")
    parser.add_argument(
        "--project",
        type=str,
        default=os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
        help="Google Cloud project ID (or set GOOGLE_CLOUD_PROJECT).",
    )
    parser.add_argument(
        "--bucket",
        type=str,
        default=os.environ.get("GUOGLESTORE_BUCKET", ""),
        help="GCS bucket name (or set GUOGLESTORE_BUCKET).",
    )
    parser.add_argument(
        "--prefix",
        type=str,
        default=os.environ.get("GUOGLESTORE_GCS_PREFIX", "guoglestore-demo"),
        help="GCS object prefix.",
    )
    parser.add_argument(
        "--bq-location",
        type=str,
        default="US",
        help="BigQuery dataset location.",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=REPO_ROOT / "generated",
        help="Local working directory for generated CSVs/docs/manifest.",
    )
    parser.add_argument(
        "--okf-dir",
        type=Path,
        default=REPO_ROOT / "okf_bundle",
        help="Path to the OKF v0.3 bundle directory.",
    )
    parser.add_argument(
        "--run-dbt",
        action="store_true",
        help="Build guoglestore_mart via isolated dbt-bigquery instead of fast-path CSV bootstrap.",
    )
    args = parser.parse_args()

    if not args.project or not args.bucket:
        raise ValueError(
            "Both GOOGLE_CLOUD_PROJECT (--project) and GUOGLESTORE_BUCKET (--bucket) are required."
        )

    summary = deploy_phase1(
        project_id=args.project,
        bucket_name=args.bucket,
        prefix=args.prefix,
        bq_location=args.bq_location,
        work_dir=args.work_dir,
        okf_dir=args.okf_dir,
        run_dbt=args.run_dbt,
    )
    sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
