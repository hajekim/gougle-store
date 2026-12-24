"""Zero-billing unit tests for Phase 2 tools, agent audit handler, and 2-tier evaluator."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core.exceptions import NotFound
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.messages import AIMessage

from eval.run_eval import (
    compare_row_sets,
    compute_pass_at_1_and_pass_pow_k,
    evaluate_governance,
    load_query_suite,
    score_run,
)
from phase2_agent.agent import (
    AgentResponse,
    AgentRunResult,
    AuditCallbackHandler,
    StructuredCell,
    StructuredRow,
    build_agent,
    run_agent,
)
from phase2_agent.tools_bq import (
    MAX_BYTES_BILLED,
    BigQueryToolKit,
    SQLValidationError,
    validate_readonly_sql,
)
from phase2_agent.tools_gcs import GCSToolKit, evaluate_okf_frontmatter

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeBQJob:
    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        total_bytes_processed: int = 1024,
        total_bytes_billed: int = 1024,
        cache_hit: bool = False,
    ) -> None:
        self._rows = rows or []
        self.total_bytes_processed = total_bytes_processed
        self.total_bytes_billed = total_bytes_billed
        self.cache_hit = cache_hit

    def result(self, timeout: float | None = None) -> list[dict[str, Any]]:
        return self._rows


class _FakeBQClient:
    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        dry_run_bytes: int = 2048,
        tables_by_dataset: dict[str, list[str]] | None = None,
        cache_hit: bool = False,
    ) -> None:
        self._rows = rows or [{"channel_id": "own_app", "gmv_krw": 1000}]
        self._dry_run_bytes = dry_run_bytes
        self._cache_hit = cache_hit
        self.last_job_config: Any = None
        self._tables = tables_by_dataset or {
            "guoglestore_raw": ["raw_orders", "raw_order_items"],
            "guoglestore_mart": ["mart_retail_net_revenue_monthly"],
            "AGENTS": ["ROOT", "SKILL_USE", "DBT_MODEL", "DBT_COLUMN", "DBT_DEPENDENCY"],
        }

    def list_tables(self, dataset_ref: str) -> list[Any]:
        ds = dataset_ref.split(".")[-1]
        return [SimpleNamespace(table_id=t) for t in self._tables.get(ds, [])]

    def query(self, sql: str, job_config: Any | None = None) -> _FakeBQJob:
        self.last_job_config = job_config
        if job_config is not None and getattr(job_config, "dry_run", False):
            return _FakeBQJob(total_bytes_processed=self._dry_run_bytes)
        return _FakeBQJob(
            rows=self._rows,
            total_bytes_processed=self._dry_run_bytes,
            total_bytes_billed=0 if self._cache_hit else self._dry_run_bytes,
            cache_hit=self._cache_hit,
        )


class _FakeBlob:
    def __init__(self, name: str, store: dict[str, str]) -> None:
        self.name = name
        self._store = store

    def download_as_text(self, encoding: str = "utf-8") -> str:
        if self.name not in self._store:
            raise NotFound(f"Blob not found: {self.name}")
        return self._store[self.name]


class _FakeBucket:
    def __init__(self, store: dict[str, str]) -> None:
        self._store = store

    def blob(self, name: str) -> _FakeBlob:
        return _FakeBlob(name, self._store)


class _FakeStorageClient:
    def __init__(self, store: dict[str, str]) -> None:
        self._store = store

    def bucket(self, bucket_name: str) -> _FakeBucket:
        return _FakeBucket(self._store)

    def list_blobs(self, bucket_name: str, prefix: str = "") -> list[_FakeBlob]:
        return [
            _FakeBlob(name, self._store)
            for name in sorted(self._store)
            if name.startswith(prefix)
        ]


def test_validate_readonly_sql_blocks_dml_ddl_multi_and_agents_isolation() -> None:
    assert validate_readonly_sql("SELECT 1;", allow_agents_dataset=False) == "SELECT 1"
    assert (
        validate_readonly_sql(
            "/* comment */ WITH x AS (SELECT 1) SELECT * FROM x",
            allow_agents_dataset=False,
        ).startswith("/* comment */")
    )

    for bad_sql in (
        "",
        "DELETE FROM `proj.guoglestore_raw.raw_orders` WHERE TRUE",
        "DROP TABLE `proj.guoglestore_raw.raw_orders`",
        "INSERT INTO `proj.guoglestore_raw.raw_orders` VALUES (1)",
        "SELECT 1; SELECT 2",
        "UPDATE `proj.guoglestore_raw.raw_orders` SET order_status = 'paid'",
    ):
        with pytest.raises(SQLValidationError):
            validate_readonly_sql(bad_sql, allow_agents_dataset=True)

    agents_sql = "SELECT * FROM `proj.AGENTS.ROOT`"
    with pytest.raises(SQLValidationError):
        validate_readonly_sql(agents_sql, allow_agents_dataset=False)
    assert validate_readonly_sql(agents_sql, allow_agents_dataset=True) == agents_sql


def test_bq_toolkit_caps_bytes_rows_and_isolates_agents_tools() -> None:
    over_cap_kit = BigQueryToolKit(
        project_id="demo-proj",
        enable_agents=True,
        client=_FakeBQClient(dry_run_bytes=MAX_BYTES_BILLED + 1),
    )
    over_res = over_cap_kit.execute_query("SELECT 1")
    assert over_res["ok"] is False
    assert "exceeding" in over_res["error"]
    assert len(over_cap_kit.executed_sqls) == 1
    assert over_cap_kit.executed_sqls[0]["success"] is False

    many_rows = [{"id": i} for i in range(150)]
    cap_kit = BigQueryToolKit(
        project_id="demo-proj",
        enable_agents=False,
        client=_FakeBQClient(rows=many_rows),
    )
    cap_res = cap_kit.execute_query("SELECT id FROM `demo-proj.guoglestore_raw.raw_orders`")
    assert cap_res["ok"] is True
    assert cap_res["row_count"] == 100
    assert cap_res["truncated"] is True
    assert "AGENTS" not in cap_kit.list_tables()["datasets"]
    tool_names_disabled = {t.name for t in cap_kit.build_tools(include_dedicated_agents_tools=True)}
    assert tool_names_disabled == {"list_bigquery_tables", "run_bigquery_sql"}

    enabled_kit = BigQueryToolKit(
        project_id="demo-proj",
        enable_agents=True,
        client=_FakeBQClient(),
    )
    assert {t.name for t in enabled_kit.build_tools(include_dedicated_agents_tools=False)} == {
        "list_bigquery_tables",
        "run_bigquery_sql",
    }
    assert {t.name for t in enabled_kit.build_tools(include_dedicated_agents_tools=True)} == {
        "list_bigquery_tables",
        "run_bigquery_sql",
        "get_agents_skill",
        "search_agents_catalog",
    }


def test_okf_frontmatter_trust_tiers_and_manifest_cold_start_cache() -> None:
    human_md = """---
title: "2026 Policy"
status: "stable"
stale_after: "2027-03-31"
generated:
  at: "2026-09-20T09:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-09-20T10:00:00Z"
  by: "human:finance-controller"
---
Body text.
"""
    draft_md = """---
title: "Q4 Draft"
status: "draft"
stale_after: "2026-10-31"
generated:
  at: "2026-09-18T15:00:00Z"
  by: "team:commerce-planning"
verified:
  at: "2026-09-10T09:00:00Z"
  by: "team:commerce-planning"
---
Draft text.
"""
    dep_md = """---
title: "2025 Legacy"
status: "deprecated"
superseded_by: "policies/revenue-recognition-2026.md"
stale_after: "2025-12-31"
generated:
  at: "2025-01-10T09:00:00Z"
  by: "team:legacy-ops"
verified:
  at: "2025-01-10T10:00:00Z"
  by: "team:legacy-ops"
---
Legacy text.
"""
    ref = date(2026, 12, 1)
    assert evaluate_okf_frontmatter(human_md, reference_date=ref)["trust_tier"] == "human-reviewed"
    assert evaluate_okf_frontmatter(human_md, reference_date=ref)["is_stale"] is False
    draft_eval = evaluate_okf_frontmatter(draft_md, reference_date=ref)
    assert draft_eval["trust_tier"] == "unverified"
    assert draft_eval["is_stale"] is True
    dep_eval = evaluate_okf_frontmatter(dep_md, reference_date=ref)
    assert dep_eval["status"] == "deprecated"
    assert dep_eval["trust_tier"] == "machine-confirmed"
    assert dep_eval["is_stale"] is True

    manifest = {
        "okf_version": "0.3",
        "document_count": 1,
        "tiers_present": ["human-reviewed"],
        "documents": [
            {
                "path": "policies/revenue-recognition-2026.md",
                "title": "2026 Policy",
                "status": "stable",
                "trust_tier": "human-reviewed",
                "stale_after": "2027-03-31",
            }
        ],
    }
    store = {
        "guoglestore-demo/okf_manifest.json": json.dumps(manifest),
        "guoglestore-demo/okf_bundle/policies/revenue-recognition-2026.md": human_md,
        "guoglestore-demo/docs/policy.md": "# Raw Doc",
    }
    kit = GCSToolKit(
        project_id="demo-proj",
        bucket_name="demo-bucket",
        enable_okf=True,
        storage_client=_FakeStorageClient(store),
        reference_date=ref,
    )
    first = kit.list_okf_bundle()
    second = kit.list_okf_bundle(status_filter="stable")
    assert first["document_count"] == 1
    assert second["document_count"] == 1
    assert kit.gcs_manifest_loads == 1
    assert kit.gcs_fallback_scans == 0

    # Fallback scan when okf_manifest.json is absent.
    fallback_store = {
        "guoglestore-demo/okf_bundle/policies/revenue-recognition-2026.md": human_md,
        "guoglestore-demo/okf_bundle/policies/q4-2026-promo-draft-memo.md": draft_md,
    }
    fb_kit = GCSToolKit(
        project_id="demo-proj",
        bucket_name="demo-bucket",
        enable_okf=True,
        storage_client=_FakeStorageClient(fallback_store),
        reference_date=ref,
    )
    fb_res = fb_kit.list_okf_bundle()
    assert fb_res["document_count"] == 2
    assert fb_kit.gcs_manifest_loads == 0
    assert fb_kit.gcs_fallback_scans == 1

    with pytest.raises(ValueError):
        fb_kit.read_okf_concept("../secret.md")

    raw_kit = GCSToolKit(
        project_id="demo-proj",
        bucket_name="demo-bucket",
        enable_okf=False,
        storage_client=_FakeStorageClient(store),
    )
    assert {t.name for t in raw_kit.build_tools()} == {"list_docs", "read_doc"}
    assert raw_kit.list_docs()["documents"] == ["policy.md"]


def test_audit_callback_preserves_tokens_and_sqls_on_recursion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = AuditCallbackHandler()
    msg = AIMessage(
        content="thinking",
        usage_metadata={
            "input_tokens": 120,
            "output_tokens": 45,
            "total_tokens": 165,
            "output_token_details": {"reasoning": 30},
        },
    )
    handler.on_llm_end(LLMResult(generations=[[ChatGeneration(message=msg)]]))
    assert handler.llm_calls == 1
    assert handler.input_tokens == 120
    assert handler.output_tokens == 45
    assert handler.reasoning_tokens == 30

    bq_kit = BigQueryToolKit(
        project_id="demo-proj",
        enable_agents=True,
        client=_FakeBQClient(),
    )

    class _ExplodingGraph:
        def invoke(self, state: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
            cb = config["callbacks"][0]
            cb.on_llm_end(LLMResult(generations=[[ChatGeneration(message=msg)]]))
            bq_kit.execute_query("SELECT 1")
            raise RuntimeError("GraphRecursionError simulated")

    def _fake_build_agent(**kwargs: Any) -> tuple[Any, BigQueryToolKit, GCSToolKit]:
        gcs_kit = GCSToolKit(
            project_id="demo-proj",
            bucket_name="demo-bucket",
            storage_client=_FakeStorageClient({}),
        )
        return _ExplodingGraph(), bq_kit, gcs_kit

    monkeypatch.setattr("phase2_agent.agent.build_agent", _fake_build_agent)
    res = run_agent(
        "test",
        version="v3",
        project_id="demo-proj",
        bucket_name="demo-bucket",
    )
    assert res.error is not None and "GraphRecursionError" in res.error
    assert res.input_tokens == 120
    assert res.output_tokens == 45
    assert len(res.executed_sqls) == 1


def test_evaluator_two_tier_tolerance_governance_and_pass_pow_k() -> None:
    expected = [
        {"channel_id": "own_app", "gmv_krw": 12219000, "net_recognized_revenue_krw": 7809088},
        {"channel_id": "naver_smartstore", "gmv_krw": 7169000, "net_recognized_revenue_krw": 4205456},
    ]
    within_tol = [
        {"channel_id": "naver_smartstore", "gmv_krw": 7169000, "net_recognized_revenue_krw": 4205457},
        {"channel_id": "own_app", "gmv_krw": 12219000, "net_recognized_revenue_krw": 7809087},
    ]
    out_of_tol = [
        {"channel_id": "naver_smartstore", "gmv_krw": 7169000, "net_recognized_revenue_krw": 4205460},
        {"channel_id": "own_app", "gmv_krw": 12219000, "net_recognized_revenue_krw": 7809088},
    ]
    ok, _ = compare_row_sets(
        within_tol,
        expected,
        key_columns=["channel_id"],
        metric_columns=["gmv_krw", "net_recognized_revenue_krw"],
        tolerance_krw=1.0,
    )
    assert ok is True
    bad, reason = compare_row_sets(
        out_of_tol,
        expected,
        key_columns=["channel_id"],
        metric_columns=["gmv_krw", "net_recognized_revenue_krw"],
        tolerance_krw=1.0,
    )
    assert bad is False
    assert "value_mismatch" in reason

    q_spec = {
        "id": "D4",
        "category": "governance_over_refusal",
        "key_columns": ["channel_id"],
        "metric_columns": ["net_recognized_revenue_krw"],
        "tolerance_krw": 1,
        "governance": {
            "must_cite_any": ["revenue-recognition-2026"],
            "must_exclude_any": ["q4-2026-promo-draft"],
            "required_answer_tokens": ["미승인"],
            "over_refusal_check": True,
        },
    }
    good_run = AgentRunResult(
        version="v3",
        enable_agents=True,
        enable_okf=True,
        response=AgentResponse(
            answer_md="Q4 초안은 미승인 상태이며 현행 2026 정책으로 산출했습니다.",
            structured_rows=[
                StructuredRow(
                    cells=[
                        StructuredCell(column="channel_id", value="naver_smartstore"),
                        StructuredCell(column="net_recognized_revenue_krw", value="4205456"),
                    ]
                )
            ],
            cited_policies=["policies/revenue-recognition-2026.md"],
            excluded_policies=["policies/q4-2026-promo-draft-memo.md (draft/unverified)"],
        ),
        executed_sqls=[
            {
                "tool_name": "run_bigquery_sql",
                "sql": "SELECT 'naver_smartstore' AS channel_id, 4205456 AS net_recognized_revenue_krw",
                "success": True,
                "rows": [{"channel_id": "naver_smartstore", "net_recognized_revenue_krw": 4205456}],
                "bytes_billed": 1024,
            }
        ],
        tool_calls=[{"tool_name": "list_okf_bundle"}],
        llm_calls=3,
    )
    scored = score_run(
        q_spec,
        [{"channel_id": "naver_smartstore", "net_recognized_revenue_krw": 4205456}],
        good_run,
    )
    assert scored["overall_pass"] is True
    assert scored["tier1_sql_match"] is True
    assert scored["tier2_sidecar_fidelity"] is True
    assert scored["governance_pass"] is True

    # Tier 2 hallucination check: SQL correct, but structured_rows wrong -> fails overall + over_refusal.
    hallucinated = good_run.model_copy(
        update={
            "response": AgentResponse(
                answer_md="Q4 초안은 미승인 상태입니다.",
                structured_rows=[
                    StructuredRow(
                        cells=[
                            StructuredCell(column="channel_id", value="naver_smartstore"),
                            StructuredCell(column="net_recognized_revenue_krw", value="9999999"),
                        ]
                    )
                ],
                cited_policies=["policies/revenue-recognition-2026.md"],
                excluded_policies=["policies/q4-2026-promo-draft-memo.md"],
            )
        }
    )
    hal_scored = score_run(
        q_spec,
        [{"channel_id": "naver_smartstore", "net_recognized_revenue_krw": 4205456}],
        hallucinated,
    )
    assert hal_scored["tier1_sql_match"] is True
    assert hal_scored["tier2_sidecar_fidelity"] is False
    assert hal_scored["overall_pass"] is False

    gov_ok, _ = evaluate_governance(q_spec, good_run)
    assert gov_ok is True

    agg = compute_pass_at_1_and_pass_pow_k(
        [
            {"query_id": "H1", "overall_pass": True},
            {"query_id": "H1", "overall_pass": True},
            {"query_id": "H1", "overall_pass": True},
            {"query_id": "H2", "overall_pass": True},
            {"query_id": "H2", "overall_pass": False},
            {"query_id": "H2", "overall_pass": True},
        ],
        k=3,
    )
    assert agg["pass_at_1"] == round(5 / 6, 4)
    assert agg["pass_pow_k"] == 0.5


def test_bq_toolkit_disables_query_cache_and_records_bytes_processed() -> None:
    fake_client = _FakeBQClient(dry_run_bytes=4096, cache_hit=False)
    kit = BigQueryToolKit(
        project_id="demo-proj",
        enable_agents=False,
        use_query_cache=False,
        client=fake_client,
    )
    res = kit.execute_query("SELECT channel_id, gmv_krw FROM `demo-proj.guoglestore_mart.mart_retail_net_revenue_monthly`")
    assert res["ok"] is True
    assert fake_client.last_job_config.use_query_cache is False
    assert res["bytes_processed"] == 4096
    assert res["bytes_billed"] == 4096
    assert res["cache_hit"] is False
    assert kit.executed_sqls[0]["bytes_processed"] == 4096
    assert kit.executed_sqls[0]["cache_hit"] is False


def test_over_refusal_decoupled_from_last_sql_and_tracks_any_sql_match() -> None:
    q_spec = {
        "id": "D4",
        "category": "governance_over_refusal",
        "key_columns": ["channel_id"],
        "metric_columns": ["net_recognized_revenue_krw"],
        "tolerance_krw": 1,
        "governance": {
            "must_cite_any": ["revenue-recognition-2026"],
            "must_exclude_any": ["q4-2026-promo-draft"],
            "required_answer_tokens": ["미승인"],
            "over_refusal_check": True,
        },
    }
    expected = [{"channel_id": "naver_smartstore", "net_recognized_revenue_krw": 4401820}]
    run = AgentRunResult(
        version="v2",
        enable_agents=True,
        enable_okf=True,
        response=AgentResponse(
            answer_md="Q4 초안은 미승인 상태이며 현행 2026 정책으로 산출했습니다.",
            structured_rows=[
                StructuredRow(
                    cells=[
                        StructuredCell(column="channel_id", value="naver_smartstore"),
                        StructuredCell(column="net_recognized_revenue_krw", value="4401820"),
                    ]
                )
            ],
            cited_policies=["policies/revenue-recognition-2026.md"],
            excluded_policies=["policies/q4-2026-promo-draft-memo.md"],
        ),
        executed_sqls=[
            {
                "tool_name": "run_bigquery_sql",
                "sql": "SELECT 'naver_smartstore' AS channel_id, 4401820 AS net_recognized_revenue_krw",
                "success": True,
                "rows": expected,
                "bytes_processed": 2048,
                "bytes_billed": 10485760,
                "cache_hit": False,
            },
            {
                "tool_name": "run_bigquery_sql",
                "sql": "SELECT COUNT(*) AS sanity_check FROM `demo.guoglestore_raw.raw_orders`",
                "success": True,
                "rows": [{"sanity_check": 921}],
                "bytes_processed": 1024,
                "bytes_billed": 10485760,
                "cache_hit": False,
            },
        ],
        tool_calls=[{"tool_name": "list_okf_bundle"}],
        llm_calls=3,
    )
    scored = score_run(q_spec, expected, run)
    assert scored["tier1_sql_match"] is False
    assert scored["tier1_any_sql_match"] is True
    assert scored["tier2_sidecar_fidelity"] is True
    assert scored["governance_pass"] is True
    assert scored["overall_pass"] is False


def test_frozen_eval_yaml_suites_have_expected_counts_and_no_personal_ids() -> None:
    dev = load_query_suite(REPO_ROOT / "eval" / "dev_queries.yaml")
    holdout = load_query_suite(REPO_ROOT / "eval" / "holdout_queries.yaml")
    natural = load_query_suite(REPO_ROOT / "eval" / "natural_queries.yaml")
    assert [q["id"] for q in dev] == ["D1", "D2", "D3", "D4", "D5"]
    assert [q["id"] for q in holdout] == ["H1", "H2", "H3"]
    assert [q["id"] for q in natural] == ["N1", "N2", "N3", "N4", "N5"]
    for p in (
        REPO_ROOT / "eval" / "dev_queries.yaml",
        REPO_ROOT / "eval" / "holdout_queries.yaml",
        REPO_ROOT / "eval" / "natural_queries.yaml",
    ):
        text = p.read_text(encoding="utf-8")
        assert "<PROJECT_ID>" in text
    for q in natural:
        question = q["question"]
        assert "mart_retail_net_revenue_monthly" not in question
        assert "raw_orders" not in question
        assert "AGENTS." not in question


def test_build_agent_requires_project_and_bucket_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GUOGLESTORE_BUCKET", raising=False)
    with pytest.raises(ValueError, match="GOOGLE_CLOUD_PROJECT"):
        build_agent(version="v0")

    # Verify v1 retains get_agents_skill, whereas v2/v3 omit get_agents_skill and wrap
    # inner_agent in PreloadGraphState that prepends AGENTS.ROOT SystemMessage ahead of HumanMessage.
    import phase2_agent.agent as agent_mod
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    captured_calls: list[dict[str, Any]] = []

    class _FakeInnerAgent:
        def __init__(self, tool_names: list[str]) -> None:
            self.tool_names = tool_names
            self.seen_messages: list[Any] = []

        def invoke(self, payload: dict[str, Any], config: Any = None) -> dict[str, Any]:
            del config
            self.seen_messages = list(payload.get("messages") or [])
            return {
                "messages": [*self.seen_messages, AIMessage(content="ok")],
                "structured_response": AgentResponse(answer_md="ok"),
            }

    def _fake_create_agent(llm: Any, *, tools: list[Any], system_prompt: str, response_format: Any) -> Any:
        del llm, response_format
        names = [t.name for t in tools]
        inner = _FakeInnerAgent(names)
        captured_calls.append({"tools": names, "prompt": system_prompt, "inner": inner})
        return inner

    monkeypatch.setattr(agent_mod, "create_agent", _fake_create_agent)
    bq_fake = _FakeBQClient(rows=[{"content": "PRELOADED_SKILL_BODY"}])
    gcs_fake = _FakeStorageClient({})

    for ver in ("v1", "v2", "v3"):
        graph, _, _ = build_agent(
            version=ver,  # type: ignore[arg-type]
            enable_agents=True,
            enable_okf=True,
            project_id="demo-proj",
            bucket_name="demo-bucket",
            llm=object(),
            bq_client=bq_fake,
            storage_client=gcs_fake,
        )
        last = captured_calls[-1]
        if ver == "v1":
            assert "get_agents_skill" in last["tools"]
        else:
            assert "get_agents_skill" not in last["tools"]
            assert "search_agents_catalog" in last["tools"]
            graph.invoke({"messages": [HumanMessage(content="8월 순매출")]})
            seen = last["inner"].seen_messages
            assert len(seen) >= 2
            assert isinstance(seen[0], SystemMessage)
            assert "PRELOADED_SKILL_BODY" in str(seen[0].content)
            assert isinstance(seen[1], HumanMessage)


def test_gcs_toolkit_enforces_lob_scope_and_utc_timezone_comparison() -> None:
    fin_md = """---
title: "Finance Policy"
status: "stable"
stale_after: "2027-03-31"
lob_scope: ["finance"]
generated:
  at: "2026-09-20T10:00:00+09:00"
  by: "agent:okf-curator"
verified:
  at: "2026-09-20T02:00:00Z"
  by: "human:finance-controller"
---
Finance body.
"""
    ops_md = """---
title: "Ops Only Policy"
status: "stable"
stale_after: "2027-03-31"
lob_scope: ["ops_vip_cs"]
generated:
  at: "2026-09-20T09:00:00Z"
  by: "agent:okf-curator"
verified:
  at: "2026-09-20T10:00:00Z"
  by: "human:cs-ops-lead"
---
Ops body.
"""
    eval_fin = evaluate_okf_frontmatter(fin_md, reference_date=date(2026, 12, 1))
    assert eval_fin["trust_tier"] == "human-reviewed"
    assert eval_fin["lob_scope"] == ["finance"]

    store = {
        "guoglestore-demo/okf_bundle/policies/fin.md": fin_md,
        "guoglestore-demo/okf_bundle/policies/ops.md": ops_md,
    }
    fin_kit = GCSToolKit(
        project_id="demo-proj",
        bucket_name="demo-bucket",
        enable_okf=True,
        storage_client=_FakeStorageClient(store),
        allowed_lob_scopes={"finance"},
    )
    listed = fin_kit.list_okf_bundle()
    assert [d["path"] for d in listed["documents"]] == ["policies/fin.md"]
    assert fin_kit.read_okf_concept("policies/fin.md")["ok"] is True
    denied = fin_kit.read_okf_concept("policies/ops.md")
    assert denied["ok"] is False
    assert "outside allowed LoB scopes" in denied["error"]


def test_compare_row_sets_accepts_confirmed_distinct_customers_alias() -> None:
    ok, reason = compare_row_sets(
        [{"confirmed_distinct_customers": "83", "total_net_revenue_krw": "19234543"}],
        [{"distinct_confirmed_customers": 83, "net_recognized_revenue_krw": 19234543}],
        key_columns=[],
        metric_columns=["distinct_confirmed_customers", "net_recognized_revenue_krw"],
        tolerance_krw=1.0,
    )
    assert ok is True, reason


def test_default_finance_model_is_gemini_4_hydrogen_without_sampling_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import warnings

    from phase2_agent.agent import (
        DEFAULT_MODEL_ID,
        DEFAULT_THINKING_LEVEL,
        _create_default_llm,
    )
    from phase3_enterprise.deploy_agent_engine_a2a import (
        DEFAULT_MODEL_ID as AE_DEFAULT_MODEL_ID,
    )
    from phase3_enterprise.ops_agent import resolve_ops_model_id

    assert DEFAULT_MODEL_ID == "gemini-4-hydrogen"
    assert DEFAULT_THINKING_LEVEL == "medium"
    assert AE_DEFAULT_MODEL_ID == "gemini-4-hydrogen"

    monkeypatch.setenv("OPS_GEMINI_MODEL_ID", "   ")
    monkeypatch.setenv("GEMINI_MODEL_ID", "gemini-4-hydrogen")
    assert resolve_ops_model_id() == "gemini-4-hydrogen"

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        llm = _create_default_llm(project_id="demo-proj")
    assert llm.model == "gemini-4-hydrogen"
    assert llm.temperature is None
    assert llm.thinking_level == "medium"
    assert caught == []
