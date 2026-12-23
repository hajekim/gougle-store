"""Read-only BigQuery tool layer and AGENTS schema catalog tools."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from google.cloud import bigquery
from langchain_core.tools import BaseTool, tool

MAX_BYTES_BILLED = 500 * 1024 * 1024
QUERY_TIMEOUT_SECONDS = 30.0
MAX_ROWS = 100

FORBIDDEN_SQL_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "MERGE",
        "CREATE",
        "DROP",
        "ALTER",
        "TRUNCATE",
        "GRANT",
        "REVOKE",
        "EXECUTE",
        "CALL",
        "BEGIN",
        "EXPORT",
        "LOAD",
        "DECLARE",
        "SET",
    }
)

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"(?:--|# )[^\n]*|#[^\n]*")
_STRING_LITERAL_RE = re.compile(
    r"(?:[rRbB]?'''(?:\\.|[^\\])*?'''|[rRbB]?\"\"\"(?:\\.|[^\\])*?\"\"\"|"
    r"[rRbB]?'(?:\\.|[^'\\])*'|[rRbB]?\"(?:\\.|[^\"\\])*\")",
    re.DOTALL,
)
_BACKTICK_IDENT_RE = re.compile(r"`([^`]+)`")
_AGENTS_DATASET_RE = re.compile(r"\bAGENTS\s*\.", re.IGNORECASE)
_FROM_CLAUSE_RE = re.compile(
    r"\bFROM\s+(.*?)(?=\b(?:WHERE|GROUP|ORDER|HAVING|QUALIFY|LIMIT|UNION|WINDOW|INNER|LEFT|RIGHT|FULL|CROSS|JOIN|ON|USING|SET)\b|\)|$)",
    re.IGNORECASE | re.DOTALL,
)
_JOIN_TABLE_RE = re.compile(
    r"\bJOIN\s+([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+)",
    re.IGNORECASE,
)
_TABLE_REF_RE = re.compile(r"\b([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+)\b")


def _escape_like(value: str) -> str:
    """Escape LIKE wildcard and backslash characters for BigQuery ESCAPE '\\\\'."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_KEYWORD_RE = re.compile(r"\b([A-Z_]+)\b")


class SQLValidationError(ValueError):
    """Raised when a SQL statement violates read-only or dataset isolation rules."""


def _strip_comments_and_strings(sql: str) -> str:
    no_block = _BLOCK_COMMENT_RE.sub(" ", sql)
    no_str = _STRING_LITERAL_RE.sub(" '' ", no_block)
    return _LINE_COMMENT_RE.sub(" ", no_str)


def _normalize_backticks(sql: str) -> str:
    """Collapse backticked identifiers (including `proj`.`ds`.`tbl`) to dot-joined tokens."""
    collapsed = _BACKTICK_IDENT_RE.sub(lambda m: m.group(1).strip(), sql)
    return re.sub(r"\s*\.\s*", ".", collapsed)


def _extract_table_references(normalized_sql: str) -> list[str]:
    refs: list[str] = []
    for m in _FROM_CLAUSE_RE.finditer(normalized_sql):
        segment = m.group(1)
        for item in segment.split(","):
            head = item.strip()
            if not head or head.startswith("("):
                continue
            tm = _TABLE_REF_RE.match(head)
            if tm:
                refs.append(tm.group(1))
    for m in _JOIN_TABLE_RE.finditer(normalized_sql):
        refs.append(m.group(1))
    return refs


def validate_readonly_sql(
    sql: str,
    *,
    allow_agents_dataset: bool,
    allowed_project_id: str | None = None,
) -> str:
    """Validate that SQL is a single read-only SELECT/WITH query within allowed datasets.

    Regex pre-validation is a UX guardrail; actual enforcement relies on BigQuery IAM
    Read-Only roles (dataViewer + jobUser) and maximum_bytes_billed.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise SQLValidationError("SQL statement must be a non-empty string.")

    cleaned = sql.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()

    sanitized = _strip_comments_and_strings(cleaned)
    if ";" in sanitized:
        raise SQLValidationError("Multiple SQL statements are not allowed.")

    normalized = _normalize_backticks(sanitized)
    tokens = _KEYWORD_RE.findall(normalized.upper())
    if not tokens or tokens[0] not in {"SELECT", "WITH"}:
        raise SQLValidationError("Only single SELECT or WITH read-only queries are allowed.")

    forbidden_hit = [tok for tok in tokens if tok in FORBIDDEN_SQL_KEYWORDS]
    if forbidden_hit:
        raise SQLValidationError(f"Disallowed DML/DDL keyword detected: {forbidden_hit[0]}")

    if not allow_agents_dataset and _AGENTS_DATASET_RE.search(normalized):
        raise SQLValidationError("AGENTS dataset access is disabled in the current mode.")

    allowed_datasets = {"guoglestore_raw", "guoglestore_mart"}
    if allow_agents_dataset:
        allowed_datasets.add("AGENTS")

    for raw_ref in _extract_table_references(normalized):
        parts = [p for p in raw_ref.split(".") if p]
        if any(p.upper() == "INFORMATION_SCHEMA" for p in parts):
            raise SQLValidationError("INFORMATION_SCHEMA access is not allowed.")
        if len(parts) >= 3:
            if parts[0].lower() == "bigquery-public-data":
                raise SQLValidationError("External public dataset access is not allowed.")
            if allowed_project_id and parts[0] != allowed_project_id:
                raise SQLValidationError(f"Cross-project dataset access is not allowed: {parts[0]}")
            dataset = parts[1]
        elif len(parts) == 2:
            dataset = parts[0]
        else:
            continue
        if dataset not in allowed_datasets:
            raise SQLValidationError(f"Disallowed dataset reference: {dataset}")

    return cleaned


def _serialize_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value) if value % 1 else int(value)
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_value(v) for v in value]
    return value


class BigQueryToolKit:
    """Mode-scoped BigQuery tools with dry-run byte cap, row cap, and SQL audit log."""

    def __init__(
        self,
        *,
        project_id: str,
        enable_agents: bool = True,
        client: Any | None = None,
        max_bytes_billed: int = MAX_BYTES_BILLED,
        timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
        max_rows: int = MAX_ROWS,
    ) -> None:
        if not project_id:
            raise ValueError("project_id is required for BigQueryToolKit.")
        self.project_id = project_id
        self.enable_agents = enable_agents
        self._client = client
        self.max_bytes_billed = max_bytes_billed
        self.timeout_seconds = timeout_seconds
        self.max_rows = max_rows
        self.executed_sqls: list[dict[str, Any]] = []

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = bigquery.Client(project=self.project_id)
        return self._client

    def _allowed_datasets(self) -> list[str]:
        datasets = ["guoglestore_raw", "guoglestore_mart"]
        if self.enable_agents:
            datasets.append("AGENTS")
        return datasets

    def execute_query(
        self,
        sql: str,
        *,
        tool_name: str = "run_bigquery_sql",
        query_parameters: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Validate, dry-run, execute a read-only query, and append an audit log record."""
        try:
            validated_sql = validate_readonly_sql(
                sql,
                allow_agents_dataset=self.enable_agents,
                allowed_project_id=self.project_id,
            )
        except SQLValidationError as err:
            record = {
                "tool_name": tool_name,
                "sql": sql,
                "success": False,
                "error": str(err),
                "row_count": 0,
                "bytes_billed": 0,
                "rows": [],
            }
            self.executed_sqls.append(record)
            return {"ok": False, "error": str(err)}

        try:
            params = list(query_parameters or [])
            dry_cfg = bigquery.QueryJobConfig(
                dry_run=True,
                use_query_cache=False,
                query_parameters=params,
            )
            dry_job = self.client.query(validated_sql, job_config=dry_cfg)
            est_bytes = int(getattr(dry_job, "total_bytes_processed", 0) or 0)
            if est_bytes > self.max_bytes_billed:
                msg = (
                    f"Query dry-run estimated {est_bytes} bytes, exceeding "
                    f"limit of {self.max_bytes_billed} bytes."
                )
                self.executed_sqls.append(
                    {
                        "tool_name": tool_name,
                        "sql": validated_sql,
                        "success": False,
                        "error": msg,
                        "row_count": 0,
                        "bytes_billed": 0,
                        "rows": [],
                    }
                )
                return {"ok": False, "error": msg}

            run_cfg = bigquery.QueryJobConfig(
                maximum_bytes_billed=self.max_bytes_billed,
                use_query_cache=True,
                query_parameters=params,
            )
            job = self.client.query(validated_sql, job_config=run_cfg)
            result_iter = job.result(timeout=self.timeout_seconds)

            rows: list[dict[str, Any]] = []
            truncated = False
            for idx, row in enumerate(result_iter):
                if idx >= self.max_rows:
                    truncated = True
                    break
                rows.append({k: _serialize_value(v) for k, v in dict(row).items()})

            bytes_billed = int(getattr(job, "total_bytes_billed", 0) or 0)
            record = {
                "tool_name": tool_name,
                "sql": validated_sql,
                "success": True,
                "error": None,
                "row_count": len(rows),
                "truncated": truncated,
                "bytes_billed": bytes_billed,
                "rows": rows,
            }
            self.executed_sqls.append(record)
            return {
                "ok": True,
                "row_count": len(rows),
                "truncated": truncated,
                "bytes_billed": bytes_billed,
                "rows": rows,
            }
        except Exception as err:
            err_msg = f"{type(err).__name__}: {err}"
            self.executed_sqls.append(
                {
                    "tool_name": tool_name,
                    "sql": validated_sql,
                    "success": False,
                    "error": err_msg,
                    "row_count": 0,
                    "bytes_billed": 0,
                    "rows": [],
                }
            )
            return {"ok": False, "error": err_msg}

    def list_tables(self) -> dict[str, Any]:
        """List available BigQuery tables across mode-permitted datasets."""
        catalog: dict[str, list[str]] = {}
        for dataset_id in self._allowed_datasets():
            tables = self.client.list_tables(f"{self.project_id}.{dataset_id}")
            catalog[dataset_id] = sorted(t.table_id for t in tables)
        return {"project_id": self.project_id, "datasets": catalog}

    def fetch_agents_root(self) -> list[dict[str, Any]]:
        """Deterministically load AGENTS.ROOT records for v2/v3 LangGraph preload node."""
        if not self.enable_agents:
            return []
        sql = (
            f"SELECT name, type, description, content, TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.ROOT` ORDER BY name"
        )
        res = self.execute_query(sql, tool_name="preload_agents_root")
        return res.get("rows", []) if res.get("ok") else []

    def get_agents_skill(self, skill_key: str = "skill/guoglestore-retail-analyst") -> dict[str, Any]:
        """Fetch an AGENTS.ROOT skill document and its AGENTS.SKILL_USE bindings."""
        if not self.enable_agents:
            return {"ok": False, "error": "AGENTS dataset is disabled in this mode."}
        key = skill_key.strip().lower()
        params = [
            bigquery.ScalarQueryParameter("exact_key", "STRING", key),
            bigquery.ScalarQueryParameter("like_key", "STRING", f"%{_escape_like(key)}%"),
        ]
        root_sql = (
            f"SELECT name, type, description, content, TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.ROOT` "
            f"WHERE LOWER(name) = @exact_key OR LOWER(name) LIKE @like_key ESCAPE '\\\\' "
            f"ORDER BY name LIMIT 10"
        )
        root_res = self.execute_query(
            root_sql, tool_name="get_agents_skill", query_parameters=params
        )
        use_sql = (
            f"SELECT skill_name, model_unique_id, usage_notes, TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.SKILL_USE` "
            f"WHERE LOWER(skill_name) = @exact_key OR LOWER(skill_name) LIKE @like_key ESCAPE '\\\\' "
            f"ORDER BY model_unique_id LIMIT 50"
        )
        use_res = self.execute_query(
            use_sql, tool_name="get_agents_skill", query_parameters=params
        )
        return {
            "ok": bool(root_res.get("ok") and use_res.get("ok")),
            "skills": root_res.get("rows", []),
            "skill_bindings": use_res.get("rows", []),
        }

    def search_agents_catalog(self, table_or_keyword: str) -> dict[str, Any]:
        """Search AGENTS.DBT_MODEL, DBT_COLUMN, and DBT_DEPENDENCY for schema and lineage."""
        if not self.enable_agents:
            return {"ok": False, "error": "AGENTS dataset is disabled in this mode."}
        kw = table_or_keyword.strip().lower()
        params = [
            bigquery.ScalarQueryParameter("kw_pattern", "STRING", f"%{_escape_like(kw)}%"),
        ]
        model_sql = (
            f"SELECT unique_id, name, schema, description, materialization, tags, "
            f"TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.DBT_MODEL` "
            f"WHERE LOWER(name) LIKE @kw_pattern ESCAPE '\\\\' "
            f"   OR LOWER(unique_id) LIKE @kw_pattern ESCAPE '\\\\' "
            f"   OR LOWER(description) LIKE @kw_pattern ESCAPE '\\\\' "
            f"   OR EXISTS(SELECT 1 FROM UNNEST(tags) t WHERE LOWER(t) LIKE @kw_pattern ESCAPE '\\\\') "
            f"ORDER BY unique_id LIMIT 20"
        )
        col_sql = (
            f"SELECT model_unique_id, column_name, data_type, description, is_nullable, "
            f"TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.DBT_COLUMN` "
            f"WHERE LOWER(model_unique_id) LIKE @kw_pattern ESCAPE '\\\\' "
            f"   OR LOWER(column_name) LIKE @kw_pattern ESCAPE '\\\\' "
            f"   OR LOWER(description) LIKE @kw_pattern ESCAPE '\\\\' "
            f"ORDER BY model_unique_id, column_name LIMIT 60"
        )
        dep_sql = (
            f"SELECT model_unique_id, depends_on_unique_id, dependency_type, "
            f"TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.DBT_DEPENDENCY` "
            f"WHERE LOWER(model_unique_id) LIKE @kw_pattern ESCAPE '\\\\' "
            f"   OR LOWER(depends_on_unique_id) LIKE @kw_pattern ESCAPE '\\\\' "
            f"ORDER BY model_unique_id, depends_on_unique_id LIMIT 40"
        )
        models = self.execute_query(
            model_sql, tool_name="search_agents_catalog", query_parameters=params
        )
        cols = self.execute_query(
            col_sql, tool_name="search_agents_catalog", query_parameters=params
        )
        deps = self.execute_query(
            dep_sql, tool_name="search_agents_catalog", query_parameters=params
        )
        return {
            "ok": bool(models.get("ok") and cols.get("ok") and deps.get("ok")),
            "models": models.get("rows", []),
            "columns": cols.get("rows", []),
            "dependencies": deps.get("rows", []),
        }

    def build_tools(self, *, include_dedicated_agents_tools: bool) -> list[BaseTool]:
        """Return LangChain tools scoped to the active version and enable_agents flag."""
        toolkit = self

        @tool
        def list_bigquery_tables() -> str:
            """List permitted BigQuery datasets and tables in the GuogleStore project."""
            return json.dumps(toolkit.list_tables(), ensure_ascii=False)

        @tool
        def run_bigquery_sql(sql: str) -> str:
            """Run a read-only BigQuery SELECT/WITH SQL query (500MB cap, 30s timeout, 100 rows max)."""
            return json.dumps(toolkit.execute_query(sql), ensure_ascii=False)

        tools: list[BaseTool] = [list_bigquery_tables, run_bigquery_sql]

        if include_dedicated_agents_tools and self.enable_agents:

            @tool
            def get_agents_skill(skill_key: str = "skill/guoglestore-retail-analyst") -> str:
                """Fetch official SQL rules and table usage bindings from AGENTS.ROOT and AGENTS.SKILL_USE."""
                return json.dumps(toolkit.get_agents_skill(skill_key), ensure_ascii=False)

            @tool
            def search_agents_catalog(table_or_keyword: str) -> str:
                """Search AGENTS.DBT_MODEL, DBT_COLUMN (including non_additive flags & enums), and DBT_DEPENDENCY."""
                return json.dumps(toolkit.search_agents_catalog(table_or_keyword), ensure_ascii=False)

            tools.extend([get_agents_skill, search_agents_catalog])

        return tools
