"""Populate BigQuery AGENTS dataset (dbt-labs/agents_schema) from dbt manifest.json."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MANIFEST_PATH = REPO_ROOT / "dbt_project" / "target" / "manifest.json"
DEFAULT_SKILL_PATH = REPO_ROOT / "dbt_project" / "agents" / "guoglestore_retail_analyst.md"

_SOURCE_REF_RE = re.compile(r"source\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)")


def _parse_frontmatter_markdown(path: Path) -> tuple[dict[str, Any], str]:
    """Parse a Markdown document with YAML frontmatter."""
    if not path.is_file():
        raise FileNotFoundError(f"Agent skill document not found: {path}")
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    if not raw.startswith("---\n"):
        raise ValueError(f"Missing YAML frontmatter in skill document: {path}")
    end_idx = raw.find("\n---\n", 4)
    if end_idx == -1:
        raise ValueError(f"Unterminated YAML frontmatter in skill document: {path}")
    fm = yaml.safe_load(raw[4:end_idx]) or {}
    body = raw[end_idx + 5 :].strip()
    return fm, body


def _clean_meta(raw_meta: dict[str, Any] | None) -> dict[str, Any]:
    """Drop adapter-local DuckDB keys before publishing to AGENTS metadata tables."""
    return {k: v for k, v in (raw_meta or {}).items() if k != "external_location"}


def _extract_not_null_columns(nodes: dict[str, Any]) -> set[tuple[str, str]]:
    """Collect (model_or_source_unique_id, column_name) pairs covered by dbt not_null tests."""
    covered: set[tuple[str, str]] = set()
    for node in nodes.values():
        if node.get("resource_type") != "test":
            continue
        meta = node.get("test_metadata") or {}
        if meta.get("name") != "not_null":
            continue
        col_name = node.get("column_name") or (meta.get("kwargs") or {}).get("column_name")
        attached = node.get("attached_node")
        if attached and col_name:
            covered.add((attached, col_name))
            continue
        dep_nodes = (node.get("depends_on") or {}).get("nodes") or []
        if len(dep_nodes) == 1 and col_name:
            covered.add((dep_nodes[0], col_name))
    return covered


def _extract_fk_edges(nodes: dict[str, Any], source_index: dict[tuple[str, str], str]) -> list[dict[str, Any]]:
    """Extract foreign_key lineage edges from dbt relationships tests."""
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for node in nodes.values():
        if node.get("resource_type") != "test":
            continue
        tmeta = node.get("test_metadata") or {}
        if tmeta.get("name") != "relationships":
            continue
        kwargs = tmeta.get("kwargs") or {}
        col_name = node.get("column_name") or kwargs.get("column_name") or ""
        to_expr = str(kwargs.get("to", ""))
        dep_nodes = list((node.get("depends_on") or {}).get("nodes") or [])

        to_match = _SOURCE_REF_RE.search(to_expr)
        parent_uid = source_index.get((to_match.group(1), to_match.group(2))) if to_match else None
        child_uid = node.get("attached_node")
        if not child_uid:
            model_match = _SOURCE_REF_RE.search(str(kwargs.get("model", "")))
            if model_match:
                child_uid = source_index.get((model_match.group(1), model_match.group(2)))
        if not child_uid and parent_uid:
            others = [uid for uid in dep_nodes if uid != parent_uid]
            child_uid = others[0] if others else None

        if child_uid and parent_uid and (child_uid, parent_uid, col_name) not in seen:
            seen.add((child_uid, parent_uid, col_name))
            edges.append(
                {
                    "model_unique_id": child_uid,
                    "depends_on_unique_id": parent_uid,
                    "dependency_type": "foreign_key",
                    "meta": {"join_key": col_name, "enforced_by": "dbt_relationships_test"},
                }
            )
    edges.sort(key=lambda r: (r["model_unique_id"], r["depends_on_unique_id"]))
    return edges


def build_agents_records(
    project_id: str = "<PROJECT_ID>",
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    skill_path: Path = DEFAULT_SKILL_PATH,
) -> dict[str, list[dict[str, Any]]]:
    """Build deterministic records for the 5 BigQuery AGENTS schema tables from dbt manifest.json."""
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"dbt manifest not found at {manifest_path}. "
            "Run `dbt build --project-dir dbt_project --profiles-dir dbt_project --target duckdb` "
            "(or `dbt parse`) first."
        )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    fm, skill_body = _parse_frontmatter_markdown(skill_path)
    skill_text = skill_body.replace("<PROJECT_ID>", project_id)
    skill_name = str(fm["skill_name"])

    root_rows: list[dict[str, Any]] = [
        {
            "name": skill_name,
            "type": str(fm.get("skill_type", "skill")),
            "description": str(fm["skill_description"]),
            "content": skill_text,
            "meta": dict(fm.get("skill_meta") or {}),
        },
        {
            "name": str(fm["catalog_name"]),
            "type": str(fm.get("catalog_type", "catalog_index")),
            "description": str(fm["catalog_description"]),
            "content": str(fm["catalog_content"]),
            "meta": dict(fm.get("catalog_meta") or {}),
        },
    ]

    nodes: dict[str, Any] = manifest.get("nodes") or {}
    sources: dict[str, Any] = manifest.get("sources") or {}
    not_null_cols = _extract_not_null_columns(nodes)

    model_rows: list[dict[str, Any]] = []
    column_rows: list[dict[str, Any]] = []
    dependency_rows: list[dict[str, Any]] = []
    source_index: dict[tuple[str, str], str] = {}

    for uid in sorted(sources):
        src = sources[uid]
        source_index[(src["source_name"], src["name"])] = uid
        src_meta = _clean_meta(src.get("meta") or (src.get("config") or {}).get("meta"))
        model_rows.append(
            {
                "unique_id": uid,
                "name": src["name"],
                "database": project_id,
                "schema": src["schema"],
                "alias": src.get("identifier") or src["name"],
                "description": src.get("description") or "",
                "materialization": "source",
                "tags": sorted(set(src.get("tags") or [])),
                "meta": src_meta,
            }
        )
        for col_name, col in (src.get("columns") or {}).items():
            col_meta = _clean_meta(col.get("meta") or (col.get("config") or {}).get("meta"))
            is_nullable = bool(col_meta.get("is_nullable", (uid, col_name) not in not_null_cols))
            column_rows.append(
                {
                    "model_unique_id": uid,
                    "column_name": col_name,
                    "data_type": col.get("data_type") or "STRING",
                    "description": col.get("description") or "",
                    "is_nullable": is_nullable,
                    "meta": {"non_additive": bool(col_meta.get("non_additive", False))},
                }
            )

    for uid in sorted(nodes):
        node = nodes[uid]
        if node.get("resource_type") != "model":
            continue
        node_cfg = node.get("config") or {}
        node_meta = _clean_meta(node.get("meta") or node_cfg.get("meta"))
        model_rows.append(
            {
                "unique_id": uid,
                "name": node["name"],
                "database": project_id,
                "schema": node["schema"],
                "alias": node.get("alias") or node["name"],
                "description": node.get("description") or "",
                "materialization": node_cfg.get("materialized", "table"),
                "tags": sorted(set(node.get("tags") or [])),
                "meta": node_meta,
            }
        )
        for col_name, col in (node.get("columns") or {}).items():
            col_meta = _clean_meta(col.get("meta") or (col.get("config") or {}).get("meta"))
            is_nullable = bool(col_meta.get("is_nullable", (uid, col_name) not in not_null_cols))
            column_rows.append(
                {
                    "model_unique_id": uid,
                    "column_name": col_name,
                    "data_type": col.get("data_type") or "STRING",
                    "description": col.get("description") or "",
                    "is_nullable": is_nullable,
                    "meta": {
                        "non_additive": bool(
                            col_meta.get("non_additive", col_name == "distinct_customers")
                        )
                    },
                }
            )
        for dep_uid in sorted(set((node.get("depends_on") or {}).get("nodes") or [])):
            dep_type = "source" if dep_uid.startswith("source.") else "model"
            dependency_rows.append(
                {
                    "model_unique_id": uid,
                    "depends_on_unique_id": dep_uid,
                    "dependency_type": dep_type,
                    "meta": {"extracted_from": "dbt_manifest_depends_on"},
                }
            )

    dependency_rows.extend(_extract_fk_edges(nodes, source_index))

    skill_use_rows: list[dict[str, Any]] = [
        {
            "skill_name": skill_name,
            "model_unique_id": row["unique_id"],
            "usage_notes": (
                "Primary certified monthly revenue mart."
                if row["unique_id"].startswith("model.")
                else f"Raw source table for drilldown and validation ({row['name']})."
            ),
            "meta": {"priority": 1 if row["unique_id"].startswith("model.") else 2},
        }
        for row in model_rows
    ]

    return {
        "ROOT": root_rows,
        "SKILL_USE": skill_use_rows,
        "DBT_MODEL": model_rows,
        "DBT_COLUMN": column_rows,
        "DBT_DEPENDENCY": dependency_rows,
    }


def export_agents_jsonl(records: dict[str, list[dict[str, Any]]], out_dir: Path) -> None:
    """Write the 5 AGENTS tables as newline-delimited JSON files for local verification."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for table_name, rows in records.items():
        target = out_dir / f"{table_name}.jsonl"
        with target.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def sync_agents_to_bigquery(
    project_id: str,
    location: str = "US",
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    skill_path: Path = DEFAULT_SKILL_PATH,
) -> dict[str, int]:
    """Create the AGENTS dataset and load all 5 uppercase tables with native JSON meta columns."""
    from google.cloud import bigquery

    client = bigquery.Client(project=project_id)
    dataset_ref = bigquery.Dataset(f"{project_id}.AGENTS")
    dataset_ref.location = location
    client.create_dataset(dataset_ref, exists_ok=True)

    schemas: dict[str, list[bigquery.SchemaField]] = {
        "ROOT": [
            bigquery.SchemaField("name", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("type", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("description", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("content", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
        "SKILL_USE": [
            bigquery.SchemaField("skill_name", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("model_unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("usage_notes", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
        "DBT_MODEL": [
            bigquery.SchemaField("unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("name", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("database", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("schema", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("alias", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("description", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("materialization", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("tags", "STRING", mode="REPEATED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
        "DBT_COLUMN": [
            bigquery.SchemaField("model_unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("column_name", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("data_type", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("description", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("is_nullable", "BOOL", mode="REQUIRED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
        "DBT_DEPENDENCY": [
            bigquery.SchemaField("model_unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("depends_on_unique_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("dependency_type", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("meta", "JSON", mode="NULLABLE"),
        ],
    }

    records = build_agents_records(
        project_id=project_id,
        manifest_path=manifest_path,
        skill_path=skill_path,
    )
    counts: dict[str, int] = {}
    for table_name, rows in records.items():
        table_id = f"{project_id}.AGENTS.{table_name}"
        job_config = bigquery.LoadJobConfig(
            schema=schemas[table_name],
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        )
        job = client.load_table_from_json(rows, table_id, job_config=job_config)
        job.result()
        counts[table_name] = len(rows)
    return counts


def main() -> None:
    """CLI entrypoint for exporting local AGENTS JSONL or syncing to BigQuery."""
    parser = argparse.ArgumentParser(
        description="Sync GuogleStore AGENTS metadata schema from dbt manifest.json."
    )
    parser.add_argument(
        "--dry-run-dir",
        type=Path,
        default=None,
        help="Export local JSONL files to this directory without calling BigQuery.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST_PATH,
        help="Path to dbt target/manifest.json.",
    )
    parser.add_argument(
        "--skill",
        type=Path,
        default=DEFAULT_SKILL_PATH,
        help="Path to Agent Skill Markdown file with YAML frontmatter.",
    )
    parser.add_argument(
        "--project",
        type=str,
        default=os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
        help="Google Cloud project ID (defaults to GOOGLE_CLOUD_PROJECT).",
    )
    parser.add_argument(
        "--location",
        type=str,
        default="US",
        help="BigQuery dataset location.",
    )
    args = parser.parse_args()

    if args.dry_run_dir is not None:
        records = build_agents_records(
            project_id=args.project or "<PROJECT_ID>",
            manifest_path=args.manifest,
            skill_path=args.skill,
        )
        export_agents_jsonl(records, args.dry_run_dir)
        return

    if not args.project:
        raise ValueError("GOOGLE_CLOUD_PROJECT or --project is required when not using --dry-run-dir.")
    sync_agents_to_bigquery(
        project_id=args.project,
        location=args.location,
        manifest_path=args.manifest,
        skill_path=args.skill,
    )


if __name__ == "__main__":
    main()
