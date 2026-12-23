"""Read-only BigQuery tool layer and AGENTS schema catalog tools."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from google.cloud import bigquery
from langchain_core.tools import BaseTool, tool

logger = logging.getLogger("guoglestore.bq")

MAX_BYTES_BILLED = 500 * 1024 * 1024
QUERY_TIMEOUT_SECONDS = 30.0
MAX_ROWS = 100
MAX_CELL_CHARS = 4096
AGENTS_ROOT_CACHE_TTL_SECONDS = 120.0

_BQ_CLIENT_CACHE: dict[str, Any] = {}
_BQ_CLIENT_LOCK = threading.Lock()
_AGENTS_ROOT_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_AGENTS_ROOT_CACHE_LOCK = threading.Lock()


def clear_agents_root_cache() -> None:
    """Clear the process-level AGENTS.ROOT preload TTL cache."""
    with _AGENTS_ROOT_CACHE_LOCK:
        _AGENTS_ROOT_CACHE.clear()


def _get_shared_bq_client(project_id: str) -> Any:
    with _BQ_CLIENT_LOCK:
        client = _BQ_CLIENT_CACHE.get(project_id)
        if client is None:
            client = bigquery.Client(project=project_id)
            _BQ_CLIENT_CACHE[project_id] = client
        return client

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

_BACKTICK_IDENT_RE = re.compile(r"`([^`]+)`")
_AGENTS_DATASET_RE = re.compile(r"\bAGENTS\s*\.", re.IGNORECASE)
_EXTERNAL_TVF_RE = re.compile(
    r"\b(?:EXTERNAL_QUERY\s*\(|ML\.[A-Z0-9_]+\s*\(|AI\.[A-Z0-9_]+\s*\(|OBJ\.[A-Z0-9_]+\s*\()",
    re.IGNORECASE,
)
_EXPRESSION_FROM_FUNC_RE = re.compile(r"\b(?:EXTRACT|TRIM|SUBSTRING)\s*\(", re.IGNORECASE)
_TVF_TABLE_REF_RE = re.compile(
    r"\bTABLE(?:\s+|\s*\(\s*)(?:\(\s*)*([A-Za-z0-9_:-]+(?:\.[A-Za-z0-9_:-]+)+)",
    re.IGNORECASE,
)
_GRAPH_TABLE_REF_RE = re.compile(
    r"\bGRAPH_TABLE\s*\(\s*([A-Za-z0-9_:-]+(?:\.[A-Za-z0-9_:-]+)+)",
    re.IGNORECASE,
)
_QUALIFIED_ROUTINE_RE = re.compile(
    r"\b([A-Za-z0-9_:-]+(?:\.[A-Za-z0-9_:-]+)+)\s*\("
)
_BQ_BUILTIN_FUNC_NAMESPACES = frozenset(
    {
        "SAFE",
        "NET",
        "HLL_COUNT",
        "KLL_QUANTILES",
        "AEAD",
        "KEYS",
        "S2",
        "ST",
    }
)
_TABLE_REF_RE = re.compile(r"([A-Za-z0-9_:-]+(?:\.[A-Za-z0-9_:-]+)+)")
_INFO_SCHEMA_RE = re.compile(r"\bINFORMATION_SCHEMA\b", re.IGNORECASE)
_CLAUSE_STOP_KEYWORDS = frozenset(
    {"WHERE", "GROUP", "ORDER", "HAVING", "QUALIFY", "LIMIT", "UNION", "WINDOW", "SET"}
)
_JOIN_STOP_KEYWORDS = _CLAUSE_STOP_KEYWORDS | frozenset(
    {"ON", "USING", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL"}
)


def _escape_like(value: str) -> str:
    """Escape LIKE wildcard and backslash characters for BigQuery ESCAPE '\\\\'."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_KEYWORD_RE = re.compile(r"\b([A-Z_]+)\b")


class SQLValidationError(ValueError):
    """Raised when a SQL statement violates read-only or dataset isolation rules."""


def _scan_backtick_end(sql: str, start: int) -> int:
    """Return index of closing unescaped backtick starting from opening backtick at `start`, or -1."""
    n = len(sql)
    j = start + 1
    while j < n:
        ch = sql[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "`":
            return j
        j += 1
    return -1


def _strip_comments_and_strings(sql: str) -> str:
    """Single-pass BigQuery lexical scanner stripping comments and string literals in source order."""
    out: list[str] = []
    n = len(sql)
    i = 0
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        # Block comment: /* ... */
        if ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                raise SQLValidationError("Unterminated block comment in SQL.")
            out.append(" ")
            i = end + 2
            continue

        # Line comments: -- ... or # ...
        if (ch == "-" and nxt == "-") or ch == "#":
            end = sql.find("\n", i)
            out.append(" ")
            i = n if end == -1 else end + 1
            continue

        # Backtick-quoted identifier: preserve verbatim for downstream table-ref extraction.
        if ch == "`":
            end = _scan_backtick_end(sql, i)
            if end == -1:
                raise SQLValidationError("Unterminated backtick identifier in SQL.")
            span = sql[i : end + 1]
            if "\\" in span:
                raise SQLValidationError(
                    "Backslash escapes inside backticked identifiers are not allowed in read-only SQL."
                )
            out.append(span)
            i = end + 1
            continue

        # String / bytes / raw literals: '', "", '''...''', """...""" with optional r/b/rb prefix.
        prefix_len = 0
        if ch in ("r", "R", "b", "B"):
            if nxt in ("'", '"'):
                prefix_len = 1
            elif nxt in ("r", "R", "b", "B") and ch.lower() != nxt.lower() and i + 2 < n and sql[i + 2] in ("'", '"'):
                prefix_len = 2
        if prefix_len > 0 or ch in ("'", '"'):
            # Ensure prefix is not the tail of an identifier (e.g. col_r'...')
            if prefix_len > 0 and i > 0 and (sql[i - 1].isalnum() or sql[i - 1] == "_"):
                out.append(ch)
                i += 1
                continue
            q_start = i + prefix_len
            quote = sql[q_start]
            if sql[q_start : q_start + 3] == quote * 3:
                delim = quote * 3
                j = q_start + 3
            else:
                delim = quote
                j = q_start + 1
            dlen = len(delim)
            closed = False
            while j < n:
                # BigQuery Standard SQL treats backslash escapes inside BOTH regular and raw
                # string literals (e.g. r'\'' escapes the quote rather than closing the literal).
                if sql[j] == "\\":
                    j += 2
                    continue
                if sql[j : j + dlen] == delim:
                    j += dlen
                    closed = True
                    break
                j += 1
            if not closed:
                raise SQLValidationError("Unterminated string literal in SQL.")
            out.append(" '' ")
            i = j
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _mask_expression_from_clauses(sql: str) -> str:
    """Mask FROM at paren depth 1 inside EXTRACT/TRIM/SUBSTRING only (skipping backtick spans)."""
    chars = list(sql)
    n = len(sql)
    for match in _EXPRESSION_FROM_FUNC_RE.finditer(sql):
        depth = 1
        idx = match.end()
        while idx < n and depth > 0:
            ch = chars[idx]
            if ch == "`":
                end_bt = _scan_backtick_end(sql, idx)
                idx = n if end_bt == -1 else end_bt + 1
                continue
            if ch == "(":
                depth += 1
                idx += 1
                continue
            if ch == ")":
                depth -= 1
                idx += 1
                continue
            if depth == 1 and idx + 4 <= n and sql[idx : idx + 4].upper() == "FROM":
                prev_ch = sql[idx - 1] if idx > 0 else " "
                next_ch = sql[idx + 4] if idx + 4 < n else " "
                prev_ok = not (prev_ch.isalnum() or prev_ch == "_")
                next_ok = not (next_ch.isalnum() or next_ch == "_")
                if prev_ok and next_ok:
                    chars[idx : idx + 4] = [" ", " ", " ", " "]
                    idx += 4
                    continue
            idx += 1
    return "".join(chars)


def _normalize_backticks(sql: str) -> str:
    """Collapse backticked identifiers (including `proj`.`ds`.`tbl`) to dot-joined tokens."""
    collapsed = _BACKTICK_IDENT_RE.sub(lambda m: f" {m.group(1).strip()} ", sql)
    return re.sub(r"\s*\.\s*", ".", collapsed)


def _extract_leading_table_ref(expr: str) -> str | None:
    normalized = _normalize_backticks(expr)
    candidate = re.sub(r"^[\s(]+", "", normalized)
    if not candidate:
        return None
    upper_head = candidate.split(None, 1)[0].upper()
    if upper_head in {"SELECT", "WITH"}:
        return None
    tm = _TABLE_REF_RE.match(candidate)
    return tm.group(1) if tm else None


def _find_matching_paren(sql: str, open_idx: int, limit: int) -> int:
    depth = 0
    i = open_idx
    while i < limit:
        ch = sql[i]
        if ch == "`":
            end_bt = _scan_backtick_end(sql, i)
            if end_bt == -1 or end_bt >= limit:
                return -1
            i = end_bt + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _iter_unquoted_keyword_ends(sql: str, keywords: frozenset[str]) -> list[tuple[str, int]]:
    """Yield (UPPER_KEYWORD, end_index) for unquoted SQL keywords outside backticks."""
    results: list[tuple[str, int]] = []
    n = len(sql)
    i = 0
    while i < n:
        ch = sql[i]
        if ch == "`":
            end_bt = _scan_backtick_end(sql, i)
            i = n if end_bt == -1 else end_bt + 1
            continue
        if ch.isalpha() or ch == "_":
            end_tok = i + 1
            while end_tok < n and (sql[end_tok].isalnum() or sql[end_tok] == "_"):
                end_tok += 1
            word = sql[i:end_tok].upper()
            if word in keywords:
                results.append((word, end_tok))
            i = end_tok
            continue
        i += 1
    return results


def _extract_from_block_tables(
    raw_masked_sql: str,
    block_start: int,
    limit: int | None = None,
    *,
    stop_keywords: frozenset[str] = _CLAUSE_STOP_KEYWORDS,
) -> list[str]:
    """Scan a FROM/JOIN block at paren depth 0, skipping backticked spans cleanly."""
    n = len(raw_masked_sql) if limit is None else min(limit, len(raw_masked_sql))
    depth = 0
    idx = block_start
    stop_pos = n
    comma_positions: list[int] = []

    while idx < n:
        ch = raw_masked_sql[idx]
        if ch == "`":
            end_bt = _scan_backtick_end(raw_masked_sql, idx)
            idx = n if end_bt == -1 else min(end_bt + 1, n)
            continue
        if ch == "(":
            depth += 1
            idx += 1
            continue
        if ch == ")":
            if depth == 0:
                stop_pos = idx
                break
            depth -= 1
            idx += 1
            continue
        if depth == 0:
            if ch == ",":
                comma_positions.append(idx)
                idx += 1
                continue
            if ch.isalpha() or ch == "_":
                end_tok = idx + 1
                while end_tok < n and (raw_masked_sql[end_tok].isalnum() or raw_masked_sql[end_tok] == "_"):
                    end_tok += 1
                word = raw_masked_sql[idx:end_tok].upper()
                if word in stop_keywords:
                    prev_idx = idx - 1
                    while prev_idx >= block_start and raw_masked_sql[prev_idx].isspace():
                        prev_idx -= 1
                    if prev_idx < block_start or raw_masked_sql[prev_idx] != ".":
                        stop_pos = idx
                        break
                idx = end_tok
                continue
        idx += 1

    refs: list[str] = []
    seg_starts = [block_start, *(pos + 1 for pos in comma_positions)]
    seg_ends = [*comma_positions, stop_pos]
    for s_start, s_end in zip(seg_starts, seg_ends):
        raw_seg = raw_masked_sql[s_start:s_end]
        stripped = raw_seg.lstrip()
        if not stripped:
            continue
        if stripped.startswith("("):
            open_idx = s_start + (len(raw_seg) - len(stripped))
            close_idx = _find_matching_paren(raw_masked_sql, open_idx, s_end)
            if close_idx != -1:
                inner_lstrip = raw_masked_sql[open_idx + 1 : close_idx].lstrip()
                first_word = inner_lstrip.split(None, 1)[0].upper() if inner_lstrip else ""
                if first_word not in {"SELECT", "WITH"}:
                    refs.extend(
                        _extract_from_block_tables(
                            raw_masked_sql,
                            open_idx + 1,
                            close_idx,
                            stop_keywords=_CLAUSE_STOP_KEYWORDS,
                        )
                    )
                    continue
        ref = _extract_leading_table_ref(raw_seg)
        if ref:
            refs.append(ref)
    return refs


def _extract_table_references(masked_with_backticks: str) -> list[str]:
    refs: list[str] = []
    for kw, kw_end in _iter_unquoted_keyword_ends(
        masked_with_backticks, frozenset({"FROM", "JOIN"})
    ):
        stops = _JOIN_STOP_KEYWORDS if kw == "JOIN" else _CLAUSE_STOP_KEYWORDS
        refs.extend(_extract_from_block_tables(masked_with_backticks, kw_end, stop_keywords=stops))
    normalized_sql = _normalize_backticks(masked_with_backticks)
    for m in _TVF_TABLE_REF_RE.finditer(normalized_sql):
        refs.append(m.group(1))
    for m in _GRAPH_TABLE_REF_RE.finditer(normalized_sql):
        refs.append(m.group(1))
    for m in _QUALIFIED_ROUTINE_RE.finditer(normalized_sql):
        routine_ref = m.group(1)
        parts = [p for p in routine_ref.split(".") if p]
        if len(parts) >= 3:
            refs.append(routine_ref)
        elif len(parts) == 2 and parts[0].upper() not in _BQ_BUILTIN_FUNC_NAMESPACES:
            refs.append(routine_ref)
    return refs


def _split_bq_table_ref(raw_ref: str) -> tuple[str | None, str | None, list[str]]:
    """Parse standard (`proj.ds.tbl`, `ds.tbl`) and domain-scoped (`dom:proj.ds.tbl`) refs."""
    if ":" in raw_ref:
        domain_prefix, remainder = raw_ref.split(":", 1)
        rest_parts = [p for p in remainder.split(".") if p]
        if len(rest_parts) < 3:
            raise SQLValidationError(f"Disallowed domain-scoped table reference: {raw_ref}")
        project = f"{domain_prefix}:{rest_parts[0]}"
        dataset = rest_parts[1]
        return project, dataset, [project, *rest_parts[1:]]
    parts = [p for p in raw_ref.split(".") if p]
    if len(parts) >= 3:
        return parts[0], parts[1], parts
    if len(parts) == 2:
        return None, parts[0], parts
    return None, None, parts


def validate_readonly_sql(
    sql: str,
    *,
    allow_agents_dataset: bool,
    allowed_project_id: str | None = None,
) -> str:
    """Validate that SQL is a single read-only SELECT/WITH query within allowed datasets.

    Lexical pre-validation is a UX guardrail; actual enforcement relies on BigQuery IAM
    Read-Only roles (dataset-scoped dataViewer + jobUser) and maximum_bytes_billed.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise SQLValidationError("SQL statement must be a non-empty string.")

    cleaned = sql.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()

    sanitized = _strip_comments_and_strings(cleaned)
    if ";" in sanitized:
        raise SQLValidationError("Multiple SQL statements are not allowed.")

    # Mask EXTRACT/TRIM/SUBSTRING FROM BEFORE unwrapping backticks so backticked
    # flexible column names containing '(' (e.g. `a(`) cannot desync paren depth.
    masked_sanitized = _mask_expression_from_clauses(sanitized)
    normalized = _normalize_backticks(sanitized)
    if _INFO_SCHEMA_RE.search(normalized):
        raise SQLValidationError("INFORMATION_SCHEMA access is not allowed.")
    if _EXTERNAL_TVF_RE.search(normalized):
        raise SQLValidationError("EXTERNAL_QUERY and ML/AI remote table functions are not allowed.")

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

    for raw_ref in _extract_table_references(masked_sanitized):
        project, dataset, parts = _split_bq_table_ref(raw_ref)
        if any(p.upper() == "INFORMATION_SCHEMA" for p in parts):
            raise SQLValidationError("INFORMATION_SCHEMA access is not allowed.")
        if project is not None:
            if project.lower() == "bigquery-public-data":
                raise SQLValidationError("External public dataset access is not allowed.")
            if allowed_project_id and project != allowed_project_id:
                raise SQLValidationError(f"Cross-project dataset access is not allowed: {project}")
        if dataset is None:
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
        use_query_cache: bool = True,
    ) -> None:
        if not project_id:
            raise ValueError("project_id is required for BigQueryToolKit.")
        self.project_id = project_id
        self.enable_agents = enable_agents
        self._client = client
        self._owns_shared_client = client is None
        self.max_bytes_billed = max_bytes_billed
        self.timeout_seconds = timeout_seconds
        self.max_rows = max_rows
        self.use_query_cache = use_query_cache
        self.executed_sqls: list[dict[str, Any]] = []

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = _get_shared_bq_client(self.project_id)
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
                use_query_cache=self.use_query_cache,
                query_parameters=params,
                job_timeout_ms=int(self.timeout_seconds * 1000),
            )
            job = self.client.query(validated_sql, job_config=run_cfg)
            try:
                try:
                    result_iter = job.result(
                        timeout=self.timeout_seconds,
                        max_results=self.max_rows + 1,
                    )
                except TypeError:
                    result_iter = job.result(timeout=self.timeout_seconds)
            except TimeoutError:
                cancel_fn = getattr(job, "cancel", None)
                if callable(cancel_fn):
                    try:
                        cancel_fn()
                    except Exception as cancel_exc:
                        logger.warning(
                            "Failed to cancel timed-out BigQuery job: %s",
                            type(cancel_exc).__name__,
                        )
                raise

            rows: list[dict[str, Any]] = []
            truncated = False
            for idx, row in enumerate(result_iter):
                if idx >= self.max_rows:
                    truncated = True
                    break
                serialized_row: dict[str, Any] = {}
                for k, v in dict(row).items():
                    sv = _serialize_value(v)
                    if isinstance(sv, str) and len(sv) > MAX_CELL_CHARS:
                        sv = sv[: MAX_CELL_CHARS - 3] + "..."
                    elif isinstance(sv, (list, dict)):
                        encoded = json.dumps(sv, ensure_ascii=False)
                        if len(encoded) > MAX_CELL_CHARS:
                            sv = encoded[: MAX_CELL_CHARS - 3] + "..."
                    serialized_row[k] = sv
                rows.append(serialized_row)

            bytes_billed = int(getattr(job, "total_bytes_billed", 0) or 0)
            bytes_processed = int(getattr(job, "total_bytes_processed", 0) or 0)
            cache_hit = bool(getattr(job, "cache_hit", False))
            record = {
                "tool_name": tool_name,
                "sql": validated_sql,
                "success": True,
                "error": None,
                "row_count": len(rows),
                "truncated": truncated,
                "bytes_billed": bytes_billed,
                "bytes_processed": bytes_processed,
                "cache_hit": cache_hit,
                "rows": rows,
            }
            self.executed_sqls.append(record)
            return {
                "ok": True,
                "row_count": len(rows),
                "truncated": truncated,
                "bytes_billed": bytes_billed,
                "bytes_processed": bytes_processed,
                "cache_hit": cache_hit,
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
        use_cache = self._owns_shared_client and self.use_query_cache
        if use_cache:
            now = time.monotonic()
            with _AGENTS_ROOT_CACHE_LOCK:
                cached = _AGENTS_ROOT_CACHE.get(self.project_id)
                if cached is not None and (now - cached[0]) < AGENTS_ROOT_CACHE_TTL_SECONDS:
                    return [dict(r) for r in cached[1]]
        sql = (
            f"SELECT name, type, description, content, TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.ROOT` ORDER BY name"
        )
        res = self.execute_query(sql, tool_name="preload_agents_root")
        rows = res.get("rows", []) if res.get("ok") else []
        if use_cache and rows:
            with _AGENTS_ROOT_CACHE_LOCK:
                _AGENTS_ROOT_CACHE[self.project_id] = (time.monotonic(), [dict(r) for r in rows])
        return rows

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
        """Search AGENTS.DBT_MODEL, DBT_COLUMN, and DBT_DEPENDENCY for schema and lineage.

        Supports a single keyword, comma-separated table/column names, or 'all'/'*'.
        """
        if not self.enable_agents:
            return {"ok": False, "error": "AGENTS dataset is disabled in this mode."}
        raw_kw = table_or_keyword.strip().lower()
        terms = [t.strip() for t in raw_kw.split(",") if t.strip()]
        fetch_all = not terms or raw_kw in {"*", "all"}
        if fetch_all:
            patterns = ["%"]
        else:
            patterns = [f"%{_escape_like(term)}%" for term in terms[:8]]
        params = [bigquery.ArrayQueryParameter("kw_patterns", "STRING", patterns)]
        model_sql = (
            f"SELECT unique_id, name, schema, description, materialization, tags, "
            f"TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.DBT_MODEL` "
            f"WHERE EXISTS(SELECT 1 FROM UNNEST(@kw_patterns) pat WHERE "
            f"   LOWER(name) LIKE pat ESCAPE '\\\\' "
            f"   OR LOWER(unique_id) LIKE pat ESCAPE '\\\\' "
            f"   OR LOWER(description) LIKE pat ESCAPE '\\\\' "
            f"   OR EXISTS(SELECT 1 FROM UNNEST(tags) t WHERE LOWER(t) LIKE pat ESCAPE '\\\\')) "
            f"ORDER BY unique_id LIMIT 20"
        )
        col_sql = (
            f"SELECT model_unique_id, column_name, data_type, description, is_nullable, "
            f"TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.DBT_COLUMN` "
            f"WHERE EXISTS(SELECT 1 FROM UNNEST(@kw_patterns) pat WHERE "
            f"   LOWER(model_unique_id) LIKE pat ESCAPE '\\\\' "
            f"   OR LOWER(column_name) LIKE pat ESCAPE '\\\\' "
            f"   OR LOWER(description) LIKE pat ESCAPE '\\\\') "
            f"ORDER BY model_unique_id, column_name LIMIT 80"
        )
        dep_sql = (
            f"SELECT model_unique_id, depends_on_unique_id, dependency_type, "
            f"TO_JSON_STRING(meta) AS meta_json "
            f"FROM `{self.project_id}.AGENTS.DBT_DEPENDENCY` "
            f"WHERE EXISTS(SELECT 1 FROM UNNEST(@kw_patterns) pat WHERE "
            f"   LOWER(model_unique_id) LIKE pat ESCAPE '\\\\' "
            f"   OR LOWER(depends_on_unique_id) LIKE pat ESCAPE '\\\\') "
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

    def build_tools(
        self,
        *,
        include_dedicated_agents_tools: bool,
        include_get_agents_skill: bool = True,
    ) -> list[BaseTool]:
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
            if include_get_agents_skill:

                @tool
                def get_agents_skill(skill_key: str = "skill/guoglestore-retail-analyst") -> str:
                    """Fetch official SQL rules and table usage bindings from AGENTS.ROOT and AGENTS.SKILL_USE."""
                    return json.dumps(toolkit.get_agents_skill(skill_key), ensure_ascii=False)

                tools.append(get_agents_skill)

            @tool
            def search_agents_catalog(table_or_keyword: str) -> str:
                """Search AGENTS.DBT_MODEL, DBT_COLUMN (non_additive flags & enums), and DBT_DEPENDENCY. Accepts comma-separated table names or 'all'."""
                return json.dumps(toolkit.search_agents_catalog(table_or_keyword), ensure_ascii=False)

            tools.append(search_agents_catalog)

        return tools
