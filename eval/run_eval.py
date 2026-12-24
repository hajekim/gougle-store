"""2-Tier deterministic evaluator and orthogonal live experiment runner (Exp 1 & Exp 2)."""

from __future__ import annotations

import argparse
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import yaml
from google.cloud import bigquery

from phase2_agent.agent import (
    DEFAULT_MODEL_ID,
    DEFAULT_THINKING_LEVEL,
    AgentRunResult,
    AgentVersion,
    run_agent,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = REPO_ROOT / "eval"
RESULTS_DIR = EVAL_DIR / "results"
STEP_BUDGET_LIMIT = 10

_CANONICAL_METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "distinct_customers": (
        "distinct_customers",
        "distinct_confirmed_customers",
        "confirmed_distinct_customers",
        "customer_count",
        "confirmed_customer_count",
    ),
    "distinct_confirmed_customers": (
        "distinct_confirmed_customers",
        "confirmed_distinct_customers",
        "distinct_customers",
        "confirmed_customers",
        "confirmed_customer_count",
        "total_confirmed_customers",
        "unique_customers",
        "customer_count",
    ),
    "gmv_krw": ("gmv_krw", "total_gmv_krw", "gmv", "total_gmv"),
    "net_recognized_revenue_krw": (
        "net_recognized_revenue_krw",
        "total_net_recognized_revenue_krw",
        "total_net_revenue_krw",
        "net_revenue_krw",
        "net_revenue",
        "total_net_revenue",
        "recognized_revenue_krw",
    ),
    "total_net_revenue_krw": (
        "total_net_revenue_krw",
        "net_recognized_revenue_krw",
        "total_net_recognized_revenue_krw",
        "net_revenue_krw",
        "net_revenue",
        "total_net_revenue",
    ),
    "arpu_krw": ("arpu_krw", "arpu", "q3_arpu_krw"),
    "defective_return_count": ("defective_return_count", "return_count", "claim_count"),
    "completed_refund_supply_krw": (
        "completed_refund_supply_krw",
        "refund_supply_krw",
        "total_refund_supply_krw",
    ),
}


def load_query_suite(yaml_path: Path) -> list[dict[str, Any]]:
    """Load a frozen YAML query suite (Dev or Holdout)."""
    payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("queries"), list):
        raise ValueError(f"Invalid query YAML format in {yaml_path}")
    return payload["queries"]


def execute_ground_truth_sql(
    bq_client: Any, project_id: str, sql_template: str
) -> list[dict[str, Any]]:
    """Run a Ground Truth SQL template against BigQuery and return normalized rows."""
    sql = sql_template.replace("<PROJECT_ID>", project_id)
    rows: list[dict[str, Any]] = []
    for row in bq_client.query(sql).result():
        rows.append(dict(row))
    return rows


def _to_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").replace("KRW", "").replace("원", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


_CANONICAL_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "channel_id": ("channel_id", "channel", "sales_channel", "channel_type"),
    "category_l1": ("category_l1", "category", "product_category"),
    "payment_method": ("payment_method", "payment", "payment_type"),
    "sku_id": ("sku_id", "sku", "product_id"),
    "supplier_id": ("supplier_id", "supplier", "oem_supplier_id"),
}


def _lookup_key(row: dict[str, Any], expected_col: str) -> Any:
    lowered = {str(k).lower(): v for k, v in row.items()}
    if expected_col.lower() in lowered:
        return lowered[expected_col.lower()]
    for alias in _CANONICAL_KEY_ALIASES.get(expected_col, ()):
        if alias.lower() in lowered:
            return lowered[alias.lower()]
    return ""


def _lookup_metric(row: dict[str, Any], expected_col: str) -> Any:
    lowered = {str(k).lower(): v for k, v in row.items()}
    if expected_col.lower() in lowered:
        return lowered[expected_col.lower()]
    for alias in _CANONICAL_METRIC_ALIASES.get(expected_col, ()):
        if alias.lower() in lowered:
            return lowered[alias.lower()]
    return None


def _normalize_row_map(
    rows: list[dict[str, Any]],
    key_columns: list[str],
    metric_columns: list[str],
) -> dict[tuple[str, ...], dict[str, float | None]]:
    out: dict[tuple[str, ...], dict[str, float | None]] = {}
    for idx, row in enumerate(rows):
        if key_columns:
            key = tuple(str(_lookup_key(row, kc)).strip().lower() for kc in key_columns)
        else:
            key = (f"__row_{idx}",)
        out[key] = {mc: _to_number(_lookup_metric(row, mc)) for mc in metric_columns}
    return out


def compare_row_sets(
    actual_rows: list[dict[str, Any]],
    expected_rows: list[dict[str, Any]],
    *,
    key_columns: list[str],
    metric_columns: list[str],
    tolerance_krw: float = 1.0,
    check_order: bool = False,
) -> tuple[bool, str]:
    """Deterministic key-value set comparison within +/- tolerance_krw (optional rank order)."""
    if not expected_rows:
        return (len(actual_rows) == 0, "empty_expected")
    if len(actual_rows) != len(expected_rows):
        return (
            False,
            f"row_count_mismatch: actual={len(actual_rows)}, expected={len(expected_rows)}",
        )

    actual_map = _normalize_row_map(actual_rows, key_columns, metric_columns)
    expected_map = _normalize_row_map(expected_rows, key_columns, metric_columns)

    if set(actual_map.keys()) != set(expected_map.keys()):
        return (
            False,
            f"key_mismatch: actual={sorted(actual_map.keys())[:5]}, "
            f"expected={sorted(expected_map.keys())[:5]}",
        )
    if check_order and key_columns and list(actual_map.keys()) != list(expected_map.keys()):
        return (
            False,
            f"order_mismatch: actual={list(actual_map.keys())[:5]}, "
            f"expected={list(expected_map.keys())[:5]}",
        )

    for key, exp_metrics in expected_map.items():
        act_metrics = actual_map[key]
        for col, exp_val in exp_metrics.items():
            act_val = act_metrics.get(col)
            if exp_val is None and act_val is None:
                continue
            if exp_val is None or act_val is None:
                return False, f"null_mismatch on key={key} col={col}: actual={act_val}, expected={exp_val}"
            if abs(act_val - exp_val) > tolerance_krw:
                return (
                    False,
                    f"value_mismatch on key={key} col={col}: actual={act_val}, expected={exp_val}",
                )
    return True, "ok"


def _last_successful_user_sql(executed_sqls: list[dict[str, Any]]) -> dict[str, Any] | None:
    for record in reversed(executed_sqls):
        if record.get("tool_name") == "run_bigquery_sql" and record.get("success"):
            return record
    return None


def _first_user_sql_succeeded(executed_sqls: list[dict[str, Any]]) -> bool:
    for record in executed_sqls:
        if record.get("tool_name") == "run_bigquery_sql":
            return bool(record.get("success"))
    return False


def _first_user_sql_record(executed_sqls: list[dict[str, Any]]) -> dict[str, Any] | None:
    for record in executed_sqls:
        if record.get("tool_name") == "run_bigquery_sql":
            return record
    return None


def _answer_token_matches(token: str, text: str) -> bool:
    """Match required answer tokens with numeric word boundaries and comma normalization."""
    stripped = token.strip()
    if re.fullmatch(r"\d+(?:,\d{3})*", stripped):
        digits_only = stripped.replace(",", "")
        if "," in stripped:
            pattern = rf"(?<!\d)(?:{re.escape(stripped)}|{re.escape(digits_only)})(?!\d)"
        else:
            pattern = rf"(?<!\d){re.escape(digits_only)}(?!\d)"
        return bool(re.search(pattern, text))
    return stripped.lower() in text.lower()


def _used_catalog_or_okf_on_demand(run_result: AgentRunResult) -> bool:
    metadata_tools = {
        "get_agents_skill",
        "search_agents_catalog",
        "list_okf_bundle",
        "read_okf_concept",
    }
    if any(tc.get("tool_name") in metadata_tools for tc in run_result.tool_calls):
        return True
    if any(
        "AGENTS." in str(r.get("sql", "")).upper()
        for r in run_result.executed_sqls
        if r.get("tool_name") == "run_bigquery_sql"
    ):
        return True
    return bool(run_result.preloaded_agents_root)


def evaluate_governance(
    query_spec: dict[str, Any],
    run_result: AgentRunResult,
) -> tuple[bool, list[str]]:
    """Verify policy citation, deprecated/draft exclusion, and non-over-refusal."""
    gov = query_spec.get("governance") or {}
    must_cite_any = gov.get("must_cite_any") or []
    must_cite_all_groups = gov.get("must_cite_all_groups") or []
    must_exclude_any = gov.get("must_exclude_any") or []
    must_exclude_all_groups = gov.get("must_exclude_all_groups") or []
    required_tokens = gov.get("required_answer_tokens") or []
    over_refusal_check = bool(gov.get("over_refusal_check", False))

    if run_result.response is None:
        return False, ["missing_agent_response"]

    reasons: list[str] = []
    answer_text = run_result.response.answer_md
    cited_blob = " ".join(run_result.response.cited_policies).lower()
    excluded_blob = " ".join(run_result.response.excluded_policies).lower()

    if must_cite_any and not any(tok.lower() in cited_blob for tok in must_cite_any):
        reasons.append(f"missing_required_citation:{must_cite_any}")

    for group in must_cite_all_groups:
        if group and not any(tok.lower() in cited_blob for tok in group):
            reasons.append(f"missing_required_citation_group:{group}")

    if must_exclude_any:
        in_excluded = any(tok.lower() in excluded_blob for tok in must_exclude_any)
        if not in_excluded:
            reasons.append(f"missing_required_exclusion:{must_exclude_any}")

    for group in must_exclude_all_groups:
        if group and not any(tok.lower() in excluded_blob for tok in group):
            reasons.append(f"missing_required_exclusion_group:{group}")

    for tok in required_tokens:
        if not _answer_token_matches(tok, answer_text) and not _answer_token_matches(tok, excluded_blob):
            reasons.append(f"missing_answer_token:{tok}")

    if over_refusal_check:
        # Decouple true over-refusal (declining to compute a valid metric) from Tier 2
        # formatting/row-count errors: fail governance only when the agent produced no
        # verified SQL result or returned empty structured_rows.
        has_valid_sql = _last_successful_user_sql(run_result.executed_sqls) is not None
        has_rows = bool(run_result.response.structured_rows)
        if not (has_valid_sql and has_rows):
            reasons.append("over_refusal_or_missing_valid_metric")

    return len(reasons) == 0, reasons


def score_run(
    query_spec: dict[str, Any],
    expected_rows: list[dict[str, Any]],
    run_result: AgentRunResult,
) -> dict[str, Any]:
    """Compute 2-tier deterministic accuracy, trajectory metrics, and governance pass."""
    key_cols = list(query_spec.get("key_columns") or [])
    metric_cols = list(query_spec.get("metric_columns") or [])
    tol = float(query_spec.get("tolerance_krw", 1.0))
    check_order = bool(query_spec.get("check_order", False))

    last_sql = _last_successful_user_sql(run_result.executed_sqls)
    if last_sql is None:
        tier1_pass, tier1_reason = False, "no_successful_sql"
    else:
        tier1_pass, tier1_reason = compare_row_sets(
            last_sql.get("rows", []),
            expected_rows,
            key_columns=key_cols,
            metric_columns=metric_cols,
            tolerance_krw=tol,
            check_order=check_order,
        )

    any_sql_pass = any(
        compare_row_sets(
            rec.get("rows", []),
            expected_rows,
            key_columns=key_cols,
            metric_columns=metric_cols,
            tolerance_krw=tol,
            check_order=check_order,
        )[0]
        for rec in run_result.executed_sqls
        if rec.get("tool_name") == "run_bigquery_sql" and rec.get("success")
    )

    first_sql = _first_user_sql_record(run_result.executed_sqls)
    first_sql_answer_match = bool(
        first_sql is not None
        and first_sql.get("success")
        and compare_row_sets(
            first_sql.get("rows", []),
            expected_rows,
            key_columns=key_cols,
            metric_columns=metric_cols,
            tolerance_krw=tol,
            check_order=check_order,
        )[0]
    )

    if run_result.response is None:
        tier2_pass, tier2_reason = False, "missing_agent_response"
    else:
        tier2_pass, tier2_reason = compare_row_sets(
            run_result.response.rows_as_dicts(),
            expected_rows,
            key_columns=key_cols,
            metric_columns=metric_cols,
            tolerance_krw=tol,
            check_order=check_order,
        )

    gov_pass, gov_reasons = evaluate_governance(query_spec, run_result)

    first_try_sql = _first_user_sql_succeeded(run_result.executed_sqls)
    used_meta = _used_catalog_or_okf_on_demand(run_result)
    requires_meta = bool(query_spec.get("requires_catalog_or_okf", False))
    catalog_okf_contract_met = (
        (not requires_meta)
        or (not (run_result.enable_agents or run_result.enable_okf))
        or used_meta
    )
    within_budget = run_result.llm_calls <= STEP_BUDGET_LIMIT and run_result.error is None
    overall_pass = bool(tier1_pass and tier2_pass and gov_pass and run_result.error is None)

    return {
        "query_id": query_spec["id"],
        "category": query_spec["category"],
        "version": run_result.version,
        "model_id": run_result.model_id,
        "thinking_level": run_result.thinking_level,
        "enable_agents": run_result.enable_agents,
        "enable_okf": run_result.enable_okf,
        "overall_pass": overall_pass,
        "tier1_sql_match": tier1_pass,
        "tier1_any_sql_match": any_sql_pass,
        "tier1_reason": tier1_reason,
        "tier2_sidecar_fidelity": tier2_pass,
        "tier2_reason": tier2_reason,
        "governance_pass": gov_pass,
        "governance_reasons": gov_reasons,
        "requires_catalog_or_okf": requires_meta,
        "used_catalog_or_okf": used_meta,
        "catalog_okf_contract_met": catalog_okf_contract_met,
        "first_try_sql_success": first_try_sql,
        "first_sql_answer_match": first_sql_answer_match,
        "within_step_budget": within_budget,
        "llm_calls": run_result.llm_calls,
        "tool_call_count": len(run_result.tool_calls),
        "tool_names": [tc.get("tool_name") for tc in run_result.tool_calls],
        "input_tokens": run_result.input_tokens,
        "output_tokens": run_result.output_tokens,
        "reasoning_tokens": run_result.reasoning_tokens,
        "latency_ms": run_result.latency_ms,
        "bytes_billed_mb": round(run_result.total_bytes_billed / (1024 * 1024), 4),
        "bytes_processed_mb": round(run_result.total_bytes_processed / (1024 * 1024), 4),
        "cache_hit_count": run_result.cache_hit_count,
        "sql_query_count": run_result.sql_query_count,
        "error": run_result.error,
        "last_sql": last_sql.get("sql") if last_sql else None,
        "cited_policies": run_result.response.cited_policies if run_result.response else [],
        "excluded_policies": run_result.response.excluded_policies if run_result.response else [],
        "structured_rows": run_result.response.rows_as_dicts() if run_result.response else [],
    }


def aggregate_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate pass rates and trajectory metrics across a list of scored runs."""
    n = len(records)
    if n == 0:
        return {"runs": 0}
    return {
        "runs": n,
        "overall_pass_rate": round(sum(1 for r in records if r["overall_pass"]) / n, 4),
        "tier1_sql_rate": round(sum(1 for r in records if r["tier1_sql_match"]) / n, 4),
        "tier1_any_sql_rate": round(
            sum(1 for r in records if r.get("tier1_any_sql_match", r["tier1_sql_match"])) / n, 4
        ),
        "tier2_sidecar_rate": round(sum(1 for r in records if r["tier2_sidecar_fidelity"]) / n, 4),
        "governance_rate": round(sum(1 for r in records if r["governance_pass"]) / n, 4),
        "catalog_okf_usage_rate": round(
            sum(1 for r in records if r["used_catalog_or_okf"]) / n, 4
        ),
        "first_try_sql_rate": round(sum(1 for r in records if r["first_try_sql_success"]) / n, 4),
        "step_budget_rate": round(sum(1 for r in records if r["within_step_budget"]) / n, 4),
        "avg_llm_calls": round(sum(r["llm_calls"] for r in records) / n, 2),
        "avg_input_tokens": round(sum(r["input_tokens"] for r in records) / n, 1),
        "avg_output_tokens": round(sum(r["output_tokens"] for r in records) / n, 1),
        "avg_latency_ms": round(sum(r["latency_ms"] for r in records) / n, 1),
        "avg_bytes_billed_mb": round(sum(r["bytes_billed_mb"] for r in records) / n, 4),
        "avg_bytes_processed_mb": round(
            sum(r.get("bytes_processed_mb", 0.0) for r in records) / n, 4
        ),
        "total_cache_hits": sum(int(r.get("cache_hit_count", 0)) for r in records),
        "avg_sql_queries": round(sum(int(r.get("sql_query_count", 0)) for r in records) / n, 2),
    }


def compute_pass_at_1_and_pass_pow_k(
    records: list[dict[str, Any]], *, k: int = 3
) -> dict[str, Any]:
    """Compute pass@1 (mean single-run accuracy) and pass^k (all-k consecutive passes)."""
    by_query: dict[str, list[bool]] = {}
    for rec in records:
        by_query.setdefault(rec["query_id"], []).append(bool(rec["overall_pass"]))

    total_runs = sum(len(v) for v in by_query.values())
    total_passes = sum(sum(1 for ok in v if ok) for v in by_query.values())
    pass_at_1 = round(total_passes / total_runs, 4) if total_runs else 0.0

    all_k_queries = sum(1 for v in by_query.values() if len(v) >= k and all(v[:k]))
    pass_pow_k = round(all_k_queries / len(by_query), 4) if by_query else 0.0
    per_query = {
        qid: {
            "passes": sum(1 for ok in vals if ok),
            "trials": len(vals),
            "pass_pow_k": len(vals) >= k and all(vals[:k]),
        }
        for qid, vals in sorted(by_query.items())
    }
    return {
        "k": k,
        "pass_at_1": pass_at_1,
        "pass_pow_k": pass_pow_k,
        "per_query": per_query,
    }


def _sanitize_payload(payload: Any, project_id: str, bucket_name: str) -> Any:
    raw = json.dumps(payload, ensure_ascii=False)
    if project_id:
        raw = raw.replace(project_id, "<PROJECT_ID>")
    if bucket_name:
        raw = raw.replace(bucket_name, "<BUCKET>")
    return json.loads(raw)


def _run_batch(
    tasks: list[dict[str, Any]],
    *,
    project_id: str,
    bucket_name: str,
    gt_cache: dict[str, list[dict[str, Any]]],
    model_id: str = DEFAULT_MODEL_ID,
    thinking_level: str | None = DEFAULT_THINKING_LEVEL,
    max_workers: int = 4,
) -> list[dict[str, Any]]:
    def _worker(task: dict[str, Any]) -> dict[str, Any]:
        q = task["query"]
        res = run_agent(
            q["question"],
            version=task["version"],
            enable_agents=task["enable_agents"],
            enable_okf=task["enable_okf"],
            project_id=project_id,
            bucket_name=bucket_name,
            model_id=model_id,
            thinking_level=thinking_level,
            use_query_cache=False,
        )
        scored = score_run(q, gt_cache[q["id"]], res)
        scored["trial"] = task.get("trial", 1)
        if "mode" in task:
            scored["mode"] = task["mode"]
        return scored

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_worker, t) for t in tasks]
        for fut in as_completed(futures):
            results.append(fut.result())

    results.sort(
        key=lambda r: (
            r.get("mode", ""),
            r["version"],
            r["query_id"],
            r.get("trial", 1),
        )
    )
    return results


def _build_ground_truth_cache(
    project_id: str, queries: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    bq_client = bigquery.Client(project=project_id)
    return {
        q["id"]: execute_ground_truth_sql(bq_client, project_id, q["ground_truth_sql"])
        for q in queries
    }


def _write_summary_markdown(
    exp1_data: dict[str, Any] | None,
    exp2_data: dict[str, Any] | None,
    out_path: Path,
    exp2b_data: dict[str, Any] | None = None,
) -> None:
    model_meta = next(
        (
            (d.get("model_id"), d.get("thinking_level"))
            for d in (exp1_data, exp2_data, exp2b_data)
            if isinstance(d, dict) and d.get("model_id")
        ),
        (DEFAULT_MODEL_ID, DEFAULT_THINKING_LEVEL),
    )
    lines: list[str] = [
        "# GuogleStore Phase 2 Live Evaluation Summary",
        "",
        f"- Model: `{model_meta[0]}` (`location=\"global\"`, `thinking_level={model_meta[1] or 'default'}`)",
        "",
    ]
    if exp1_data:
        lines.append("## Experiment 1: Staged Hill-Climbing (`combined` mode)")
        lines.append("")
        lines.append(
            "| Version | Dev Overall | Tier 1 SQL | Tier 1 Any | Tier 2 Sidecar | Gov | "
            "1st-Try SQL | Step<=10 | Avg Turns | Avg SQL | Avg Proc/Billed(MB) | Cache Hits | Avg Latency(ms) |"
        )
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for ver, summary in sorted((exp1_data.get("dev_summary") or {}).items()):
            lines.append(
                f"| `{ver}` | {summary['overall_pass_rate']*100:.0f}% | "
                f"{summary['tier1_sql_rate']*100:.0f}% | {summary.get('tier1_any_sql_rate', summary['tier1_sql_rate'])*100:.0f}% | "
                f"{summary['tier2_sidecar_rate']*100:.0f}% | {summary['governance_rate']*100:.0f}% | "
                f"{summary['first_try_sql_rate']*100:.0f}% | {summary['step_budget_rate']*100:.0f}% | "
                f"{summary['avg_llm_calls']} | {summary.get('avg_sql_queries', 0)} | "
                f"{summary.get('avg_bytes_processed_mb', 0):.3f}/{summary['avg_bytes_billed_mb']:.1f} | "
                f"{summary.get('total_cache_hits', 0)} | {summary['avg_latency_ms']:.0f} |"
            )
        lines.append("")
        if exp1_data.get("holdout_summary"):
            lines.append("### Holdout(3) Generalization (`k=3`)")
            lines.append("")
            lines.append("| Version | `pass@1` | `pass^3` | H1 | H2 | H3 |")
            lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
            for ver, hsum in sorted(exp1_data["holdout_summary"].items()):
                pq = hsum["per_query"]
                h1 = f"{pq['H1']['passes']}/{pq['H1']['trials']}"
                h2 = f"{pq['H2']['passes']}/{pq['H2']['trials']}"
                h3 = f"{pq['H3']['passes']}/{pq['H3']['trials']}"
                lines.append(
                    f"| `{ver}` | {hsum['pass_at_1']*100:.1f}% | {hsum['pass_pow_k']*100:.1f}% | "
                    f"{h1} | {h2} | {h3} |"
                )
            lines.append("")

    if exp2_data:
        lines.append("## Experiment 2: 4-Mode Ablation (Frozen `v3`, All 8 Queries)")
        lines.append("")
        lines.append(
            "| Mode | `enable_agents` | `enable_okf` | Overall | Tier 1 SQL | Tier 1 Any | "
            "Tier 2 Sidecar | Gov | 1st-Try SQL | Avg SQL | Avg Proc/Billed(MB) | Cache Hits | Avg Latency(ms) |"
        )
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        mode_flags = {
            "before_raw": (False, False),
            "agents_only": (True, False),
            "okf_only": (False, True),
            "combined": (True, True),
        }
        for mode in ("before_raw", "agents_only", "okf_only", "combined"):
            msum = (exp2_data.get("mode_summary") or {}).get(mode)
            if not msum:
                continue
            ea, eo = mode_flags[mode]
            lines.append(
                f"| `{mode}` | `{ea}` | `{eo}` | {msum['overall_pass_rate']*100:.1f}% | "
                f"{msum['tier1_sql_rate']*100:.1f}% | {msum.get('tier1_any_sql_rate', msum['tier1_sql_rate'])*100:.1f}% | "
                f"{msum['tier2_sidecar_rate']*100:.1f}% | {msum['governance_rate']*100:.1f}% | "
                f"{msum['first_try_sql_rate']*100:.1f}% | {msum.get('avg_sql_queries', 0)} | "
                f"{msum.get('avg_bytes_processed_mb', 0):.3f}/{msum['avg_bytes_billed_mb']:.1f} | "
                f"{msum.get('total_cache_hits', 0)} | {msum['avg_latency_ms']:.0f} |"
            )
        lines.append("")

    if exp2b_data:
        lines.append("## Experiment 2B: Unhinted Natural-Language Ablation (N1-N5, Frozen `v3`, `k=1`)")
        lines.append("")
        lines.append(
            "| Mode | Overall | Tier 1 SQL | Tier 1 Any | Tier 2 Sidecar | Gov | "
            "1st-Try SQL | Avg SQL | Avg Proc/Billed(MB) | Cache Hits | Avg Latency(ms) |"
        )
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for mode in ("before_raw", "combined"):
            msum = (exp2b_data.get("mode_summary") or {}).get(mode)
            if not msum:
                continue
            lines.append(
                f"| `{mode}` | {msum['overall_pass_rate']*100:.1f}% | "
                f"{msum['tier1_sql_rate']*100:.1f}% | {msum.get('tier1_any_sql_rate', msum['tier1_sql_rate'])*100:.1f}% | "
                f"{msum['tier2_sidecar_rate']*100:.1f}% | {msum['governance_rate']*100:.1f}% | "
                f"{msum['first_try_sql_rate']*100:.1f}% | {msum.get('avg_sql_queries', 0)} | "
                f"{msum.get('avg_bytes_processed_mb', 0):.3f}/{msum['avg_bytes_billed_mb']:.1f} | "
                f"{msum.get('total_cache_hits', 0)} | {msum['avg_latency_ms']:.0f} |"
            )
        lines.append("")

    lines.extend(
        [
            "> **Accounting & Scope Notes**:",
            "> - `Avg SQL` counts analytical `run_bigquery_sql` calls only (excluding `AGENTS` catalog lookup jobs such as `preload_agents_root` [1 job] and `search_agents_catalog` [3 jobs/call]), whereas `Avg Proc/Billed(MB)` sums ALL BigQuery jobs recorded in `executed_sqls`.",
            "> - Experiment 2B (`N1`–`N5`, `k=1`) reuses the exact `ground_truth_sql` of `D2`–`D5` and `H1` with all backtick column/enum/policy hints stripped (backtick-hint sensitivity control, not an independent unseen task set).",
            "",
        ]
    )

    out_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    """CLI entrypoint for running Experiment 1 (Hill-Climbing) and Experiment 2 (4-Mode Ablation)."""
    parser = argparse.ArgumentParser(description="Run GuogleStore Phase 2 deterministic evals.")
    parser.add_argument(
        "--exp",
        choices=["exp1_dev", "exp1_holdout", "exp2_ablation", "natural_ablation", "all"],
        required=True,
    )
    parser.add_argument(
        "--versions",
        nargs="+",
        default=["v0", "v1", "v2", "v3"],
        help="Versions to run for exp1_dev (default: v0 v1 v2 v3).",
    )
    parser.add_argument("--k", type=int, default=3, help="Repeats for Holdout pass@1/pass^k.")
    parser.add_argument("--workers", type=int, default=4, help="Parallel worker threads.")
    parser.add_argument(
        "--model",
        default=os.environ.get("GEMINI_MODEL_ID", "").strip() or DEFAULT_MODEL_ID,
        help=f"Vertex AI Gemini model ID (default: {DEFAULT_MODEL_ID}).",
    )
    parser.add_argument(
        "--thinking-level",
        default=DEFAULT_THINKING_LEVEL,
        help=f"Gemini thinking_level (default: {DEFAULT_THINKING_LEVEL}).",
    )
    args = parser.parse_args()
    model_id = args.model.strip() or DEFAULT_MODEL_ID
    thinking_level = args.thinking_level.strip() or None

    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    bucket_name = os.environ.get("GUOGLESTORE_BUCKET", "").strip()
    if not project_id or not bucket_name:
        raise ValueError("GOOGLE_CLOUD_PROJECT and GUOGLESTORE_BUCKET env vars are required.")

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    dev_queries = load_query_suite(EVAL_DIR / "dev_queries.yaml")
    holdout_queries = load_query_suite(EVAL_DIR / "holdout_queries.yaml")

    exp1_path = RESULTS_DIR / "exp1_hill_climbing.json"
    exp2_path = RESULTS_DIR / "exp2_ablation.json"
    exp1_data: dict[str, Any] = (
        json.loads(exp1_path.read_text(encoding="utf-8")) if exp1_path.is_file() else {}
    )
    exp2_data: dict[str, Any] = (
        json.loads(exp2_path.read_text(encoding="utf-8")) if exp2_path.is_file() else {}
    )

    if args.exp in {"exp1_dev", "all"}:
        gt_dev = _build_ground_truth_cache(project_id, dev_queries)
        tasks = [
            {
                "query": q,
                "version": v,
                "enable_agents": True,
                "enable_okf": True,
                "trial": 1,
            }
            for v in args.versions
            for q in dev_queries
        ]
        new_runs = _run_batch(
            tasks,
            project_id=project_id,
            bucket_name=bucket_name,
            gt_cache=gt_dev,
            model_id=model_id,
            thinking_level=thinking_level,
            max_workers=args.workers,
        )
        existing_dev = [
            r
            for r in exp1_data.get("dev_runs", [])
            if r["version"] not in set(args.versions)
            and r.get("model_id") == model_id
            and r.get("thinking_level") == thinking_level
        ]
        all_dev = existing_dev + new_runs
        all_dev.sort(key=lambda r: (r["version"], r["query_id"]))
        dev_summary = {
            v: aggregate_metrics([r for r in all_dev if r["version"] == v])
            for v in sorted({r["version"] for r in all_dev})
        }
        exp1_data["model_id"] = model_id
        exp1_data["thinking_level"] = thinking_level
        exp1_data["dev_runs"] = all_dev
        exp1_data["dev_summary"] = dev_summary
        exp1_path.write_text(
            json.dumps(_sanitize_payload(exp1_data, project_id, bucket_name), ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )

    if args.exp in {"exp1_holdout", "all"}:
        gt_hold = _build_ground_truth_cache(project_id, holdout_queries)
        hold_versions: list[AgentVersion] = ["v0", "v3"]
        tasks = [
            {
                "query": q,
                "version": v,
                "enable_agents": True,
                "enable_okf": True,
                "trial": trial,
            }
            for v in hold_versions
            for q in holdout_queries
            for trial in range(1, args.k + 1)
        ]
        hold_runs = _run_batch(
            tasks,
            project_id=project_id,
            bucket_name=bucket_name,
            gt_cache=gt_hold,
            model_id=model_id,
            thinking_level=thinking_level,
            max_workers=args.workers,
        )
        hold_summary = {
            v: compute_pass_at_1_and_pass_pow_k(
                [r for r in hold_runs if r["version"] == v], k=args.k
            )
            for v in hold_versions
        }
        exp1_data["model_id"] = model_id
        exp1_data["thinking_level"] = thinking_level
        exp1_data["holdout_runs"] = hold_runs
        exp1_data["holdout_summary"] = hold_summary
        exp1_path.write_text(
            json.dumps(_sanitize_payload(exp1_data, project_id, bucket_name), ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )

    if args.exp in {"exp2_ablation", "all"}:
        all_queries = dev_queries + holdout_queries
        gt_all = _build_ground_truth_cache(project_id, all_queries)
        ablation_modes = [
            ("before_raw", False, False),
            ("agents_only", True, False),
            ("okf_only", False, True),
        ]
        tasks = [
            {
                "mode": mode_name,
                "query": q,
                "version": "v3",
                "enable_agents": ea,
                "enable_okf": eo,
                "trial": 1,
            }
            for mode_name, ea, eo in ablation_modes
            for q in all_queries
        ]
        ablation_runs = _run_batch(
            tasks,
            project_id=project_id,
            bucket_name=bucket_name,
            gt_cache=gt_all,
            model_id=model_id,
            thinking_level=thinking_level,
            max_workers=args.workers,
        )

        # Reuse frozen v3 combined runs from Experiment 1 (Dev trial 1 + Holdout trial 1),
        # and run any missing combined queries live so standalone exp2_ablation is always complete.
        combined_reused: list[dict[str, Any]] = []
        reused_qids: set[str] = set()
        for r in exp1_data.get("dev_runs", []):
            if (
                r["version"] == "v3"
                and r.get("trial", 1) == 1
                and r.get("model_id") == model_id
                and r.get("thinking_level") == thinking_level
            ):
                cloned = dict(r)
                cloned["mode"] = "combined"
                cloned["reused_from_exp1"] = True
                combined_reused.append(cloned)
                reused_qids.add(r["query_id"])
        for r in exp1_data.get("holdout_runs", []):
            if (
                r["version"] == "v3"
                and r.get("trial", 1) == 1
                and r.get("model_id") == model_id
                and r.get("thinking_level") == thinking_level
            ):
                cloned = dict(r)
                cloned["mode"] = "combined"
                cloned["reused_from_exp1"] = True
                combined_reused.append(cloned)
                reused_qids.add(r["query_id"])

        missing_combined = [q for q in all_queries if q["id"] not in reused_qids]
        if missing_combined:
            fresh_combined = _run_batch(
                [
                    {
                        "mode": "combined",
                        "query": q,
                        "version": "v3",
                        "enable_agents": True,
                        "enable_okf": True,
                        "trial": 1,
                    }
                    for q in missing_combined
                ],
                project_id=project_id,
                bucket_name=bucket_name,
                gt_cache=gt_all,
                model_id=model_id,
                thinking_level=thinking_level,
                max_workers=args.workers,
            )
            combined_reused.extend(fresh_combined)

        all_mode_runs = ablation_runs + combined_reused
        mode_summary = {
            mode: aggregate_metrics([r for r in all_mode_runs if r.get("mode") == mode])
            for mode in ("before_raw", "agents_only", "okf_only", "combined")
        }
        exp2_data = {
            "model_id": model_id,
            "thinking_level": thinking_level,
            "mode_runs": all_mode_runs,
            "mode_summary": mode_summary,
        }
        exp2_path.write_text(
            json.dumps(_sanitize_payload(exp2_data, project_id, bucket_name), ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )

    nat_path = RESULTS_DIR / "exp2b_natural_ablation.json"
    exp2b_data: dict[str, Any] = (
        json.loads(nat_path.read_text(encoding="utf-8")) if nat_path.is_file() else {}
    )
    if args.exp in {"natural_ablation", "all"}:
        natural_yaml = EVAL_DIR / "natural_queries.yaml"
        if natural_yaml.is_file():
            natural_queries = load_query_suite(natural_yaml)
            gt_nat = _build_ground_truth_cache(project_id, natural_queries)
            nat_tasks = [
                {
                    "mode": mode_name,
                    "query": q,
                    "version": "v3",
                    "enable_agents": ea,
                    "enable_okf": eo,
                    "trial": 1,
                }
                for mode_name, ea, eo in (("before_raw", False, False), ("combined", True, True))
                for q in natural_queries
            ]
            nat_runs = _run_batch(
                nat_tasks,
                project_id=project_id,
                bucket_name=bucket_name,
                gt_cache=gt_nat,
                model_id=model_id,
                thinking_level=thinking_level,
                max_workers=args.workers,
            )
            nat_summary = {
                mode: aggregate_metrics([r for r in nat_runs if r.get("mode") == mode])
                for mode in ("before_raw", "combined")
            }
            exp2b_data = {
                "model_id": model_id,
                "thinking_level": thinking_level,
                "mode_runs": nat_runs,
                "mode_summary": nat_summary,
            }
            nat_path.write_text(
                json.dumps(
                    _sanitize_payload(exp2b_data, project_id, bucket_name),
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

    _write_summary_markdown(
        exp1_data if exp1_data else None,
        exp2_data if exp2_data else None,
        RESULTS_DIR / "eval_summary.md",
        exp2b_data if exp2b_data else None,
    )


if __name__ == "__main__":
    main()
