"""Zero-billing dbt-duckdb build, +-0 KRW mart parity, and manifest.json -> AGENTS tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from phase1_data.generate_data import SEED, generate_dataset, write_dataset
from phase1_data.sync_agents_schema import build_agents_records

REPO_ROOT = Path(__file__).resolve().parent.parent
DBT_DIR = REPO_ROOT / "dbt_project"


def _find_dbt_executable() -> str | None:
    venv_dbt = Path(sys.executable).parent / "dbt"
    if venv_dbt.is_file():
        return str(venv_dbt)
    return shutil.which("dbt")


@pytest.mark.skipif(_find_dbt_executable() is None, reason="dbt-local extra not installed")
def test_dbt_duckdb_build_and_exact_zero_krw_parity(tmp_path: Path) -> None:
    dbt_bin = _find_dbt_executable()
    assert dbt_bin is not None

    ds = generate_dataset(SEED)
    write_dataset(ds, REPO_ROOT / "generated")

    duckdb_path = tmp_path / "guoglestore_test.duckdb"
    env = os.environ.copy()
    env["DBT_DUCKDB_PATH"] = str(duckdb_path)

    proc = subprocess.run(
        [
            dbt_bin,
            "build",
            "--project-dir",
            str(DBT_DIR),
            "--profiles-dir",
            str(DBT_DIR),
            "--target",
            "duckdb",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"dbt build failed:\n{proc.stdout}\n{proc.stderr}"

    con = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        rows = con.execute(
            """
            SELECT CAST(revenue_month AS VARCHAR), channel_id, category_l1,
                   distinct_customers, gmv_krw, net_recognized_revenue_krw,
                   completed_refund_supply_krw, company_coupon_krw
            FROM guoglestore_mart.mart_retail_net_revenue_monthly
            ORDER BY 1, 2, 3
            """
        ).fetchall()
    finally:
        con.close()

    dbt_map = {(r[0], r[1], r[2]): r[3:] for r in rows}
    ref_map = {
        (r["revenue_month"], r["channel_id"], r["category_l1"]): (
            r["distinct_customers"],
            r["gmv_krw"],
            r["net_recognized_revenue_krw"],
            r["completed_refund_supply_krw"],
            r["company_coupon_krw"],
        )
        for r in ds.mart_monthly
    }
    assert len(dbt_map) == len(ref_map)
    assert len(dbt_map) >= 155
    assert dbt_map == ref_map

    manifest_path = DBT_DIR / "target" / "manifest.json"
    assert manifest_path.is_file()
    records = build_agents_records(project_id="<PROJECT_ID>", manifest_path=manifest_path)
    assert len(records["ROOT"]) == 2
    assert len(records["DBT_MODEL"]) == 8
    assert len(records["DBT_COLUMN"]) == 65
    assert len(records["DBT_DEPENDENCY"]) == 11
    assert len(records["SKILL_USE"]) == 8

    for row in records["DBT_MODEL"]:
        assert "external_location" not in row["meta"]
        assert row["database"] == "<PROJECT_ID>"
    dep_types = [d["dependency_type"] for d in records["DBT_DEPENDENCY"]]
    assert dep_types.count("source") == 5
    assert dep_types.count("foreign_key") == 6
