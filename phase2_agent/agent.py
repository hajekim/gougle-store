"""GuogleStore Phase 2 LangChain + LangGraph agent (v0-v3) with AuditCallbackHandler."""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Annotated, Any, Literal, TypedDict

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AnyMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field

from phase2_agent.tools_bq import BigQueryToolKit
from phase2_agent.tools_gcs import DEFAULT_GCS_PREFIX, GCSToolKit

DEFAULT_MODEL_ID = "gemini-4-hydrogen"
DEFAULT_THINKING_LEVEL = "medium"
DEFAULT_LOCATION = "global"
DEFAULT_TIMEOUT_SECONDS = 90.0
DEFAULT_RECURSION_LIMIT = 36

AgentVersion = Literal["v0", "v1", "v2", "v3"]


class StructuredCell(BaseModel):
    """Explicit column-value pair required for Vertex AI Gemini OpenAPI function schema."""

    column: str = Field(description="Exact column name from the final BigQuery SQL result.")
    value: str = Field(description="Exact column value as a string (e.g. 'own_app' or '1234567').")


class StructuredRow(BaseModel):
    """Single result row represented as typed cells (avoids freeform dict stripping in Gemini)."""

    cells: list[StructuredCell] = Field(
        default_factory=list,
        description="All column-value cells for one row of the final verified SQL result.",
    )


class AgentResponse(BaseModel):
    """Structured output sidecar shared identically across v0-v3 for deterministic evaluation."""

    answer_md: str = Field(
        description="Clear Korean executive answer summarizing verified metrics and policy status."
    )
    structured_rows: list[StructuredRow] = Field(
        default_factory=list,
        description="Exact result rows matching the final verified BigQuery SQL output.",
    )
    cited_policies: list[str] = Field(
        default_factory=list,
        description="Valid policy/metric/incident document paths or names applied to the answer.",
    )
    excluded_policies: list[str] = Field(
        default_factory=list,
        description="Deprecated or unverified/draft document paths or names explicitly excluded with reason.",
    )

    def rows_as_dicts(self) -> list[dict[str, str]]:
        """Convert typed StructuredRow entries into flat column->value dictionaries."""
        return [{cell.column: cell.value for cell in row.cells} for row in self.structured_rows]


class AgentRunResult(BaseModel):
    """Complete execution trace and audit metrics for a single agent run."""

    version: AgentVersion
    enable_agents: bool
    enable_okf: bool
    model_id: str = DEFAULT_MODEL_ID
    thinking_level: str | None = DEFAULT_THINKING_LEVEL
    response: AgentResponse | None = None
    error: str | None = None
    executed_sqls: list[dict[str, Any]] = Field(default_factory=list)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    latency_ms: float = 0.0
    total_bytes_billed: int = 0
    total_bytes_processed: int = 0
    cache_hit_count: int = 0
    sql_query_count: int = 0
    preloaded_agents_root: bool = False


class AuditCallbackHandler(BaseCallbackHandler):
    """Accumulates LLM token usage and tool calls incrementally so errors never zero metrics."""

    def __init__(self) -> None:
        super().__init__()
        self.tool_calls: list[dict[str, Any]] = []
        self._tool_starts: dict[str, tuple[str, str, float]] = {}
        self.llm_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.reasoning_tokens = 0

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        self.llm_calls += 1
        generations = getattr(response, "generations", None) or []
        found_usage = False
        for gen_list in generations:
            for gen in gen_list:
                msg = getattr(gen, "message", None)
                usage = getattr(msg, "usage_metadata", None) if msg is not None else None
                if isinstance(usage, dict):
                    found_usage = True
                    self.input_tokens += int(usage.get("input_tokens", 0) or 0)
                    self.output_tokens += int(usage.get("output_tokens", 0) or 0)
                    out_details = usage.get("output_token_details") or {}
                    if isinstance(out_details, dict):
                        self.reasoning_tokens += int(out_details.get("reasoning", 0) or 0)
        if not found_usage:
            llm_output = getattr(response, "llm_output", None) or {}
            token_usage = llm_output.get("token_usage") or llm_output.get("usage_metadata") or {}
            if isinstance(token_usage, dict):
                self.input_tokens += int(
                    token_usage.get("input_tokens", token_usage.get("prompt_token_count", 0)) or 0
                )
                self.output_tokens += int(
                    token_usage.get("output_tokens", token_usage.get("candidates_token_count", 0))
                    or 0
                )

    def on_tool_start(
        self,
        serialized: dict[str, Any],
        input_str: str,
        *,
        run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        name = serialized.get("name", "unknown_tool")
        self._tool_starts[str(run_id)] = (name, input_str, time.perf_counter())

    def on_tool_end(self, output: Any, *, run_id: Any = None, **kwargs: Any) -> None:
        key = str(run_id)
        name, input_str, start_ts = self._tool_starts.pop(
            key, ("unknown_tool", "", time.perf_counter())
        )
        self.tool_calls.append(
            {
                "tool_name": name,
                "input": input_str[:500],
                "duration_ms": round((time.perf_counter() - start_ts) * 1000.0, 2),
                "error": None,
            }
        )

    def on_tool_error(self, error: BaseException, *, run_id: Any = None, **kwargs: Any) -> None:
        key = str(run_id)
        name, input_str, start_ts = self._tool_starts.pop(
            key, ("unknown_tool", "", time.perf_counter())
        )
        self.tool_calls.append(
            {
                "tool_name": name,
                "input": input_str[:500],
                "duration_ms": round((time.perf_counter() - start_ts) * 1000.0, 2),
                "error": f"{type(error).__name__}: {error}",
            }
        )

    def emit_structured_audit_log(
        self,
        *,
        agent_version: str = "v3",
        trace_id: str = "",
    ) -> dict[str, Any]:
        """Emit a Cloud Logging / OpenTelemetry-compatible JSON audit summary."""
        payload = {
            "severity": "INFO",
            "event": "guoglestore_agent_audit",
            "agent_version": agent_version,
            "trace_id": trace_id,
            "llm_calls": self.llm_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
            "tool_call_count": len(self.tool_calls),
            "tool_errors": sum(1 for t in self.tool_calls if t.get("error")),
        }
        logging.getLogger("guoglestore.audit").info(json.dumps(payload, ensure_ascii=False))
        return payload


def _build_system_prompt(
    *,
    version: AgentVersion,
    project_id: str,
    enable_agents: bool,
    enable_okf: bool,
) -> str:
    docs_hint = (
        "Use `list_okf_bundle` and `read_okf_concept` to check OKF v0.3 policies, incidents, "
        "and governance trust tiers."
        if enable_okf
        else "Use `list_docs` and `read_doc` to check policy and incident Markdown documents."
    )
    agents_hint = (
        f"BigQuery project `{project_id}` contains `guoglestore_raw`, `guoglestore_mart`, "
        "and the `AGENTS` metadata dataset (`ROOT`, `DBT_MODEL`, `DBT_COLUMN`, `DBT_DEPENDENCY`)."
        if enable_agents
        else f"BigQuery project `{project_id}` contains `guoglestore_raw` and `guoglestore_mart`."
    )

    if version == "v0":
        return (
            "You are the GuogleStore Korean Retail Analytics Agent.\n"
            f"{agents_hint}\n"
            f"{docs_hint}\n"
            "Answer in Korean and populate `AgentResponse` (`answer_md`, `structured_rows`, "
            "`cited_policies`, `excluded_policies`) with exact numbers from your verified SQL output."
        )

    if version == "v1":
        dedicated = (
            "Use `get_agents_skill` and `search_agents_catalog` to inspect SQL rules, table grain, "
            "column enum values, and lineage before writing SQL."
            if enable_agents
            else "Inspect available tables with `list_bigquery_tables` before writing SQL."
        )
        return (
            "You are the GuogleStore Korean Retail Analytics Agent.\n"
            f"{agents_hint}\n"
            f"{dedicated}\n"
            f"{docs_hint}\n"
            "Answer in Korean and populate `AgentResponse` (`answer_md`, `structured_rows`, "
            "`cited_policies`, `excluded_policies`) with exact numbers from your verified SQL output."
        )

    if version == "v2":
        dedicated = (
            "The `AGENTS.ROOT` skill is preloaded in your context. Use `search_agents_catalog` "
            "whenever you need column definitions, non-additive flags, enum values, or lineage."
            if enable_agents
            else "Inspect available tables with `list_bigquery_tables` before writing SQL."
        )
        return (
            "You are the GuogleStore Korean Retail Analytics Agent.\n"
            f"{agents_hint}\n"
            f"{dedicated}\n"
            f"{docs_hint}\n"
            "Answer in Korean and populate `AgentResponse` (`answer_md`, `structured_rows`, "
            "`cited_policies`, `excluded_policies`) with exact numbers from your verified SQL output."
        )

    # v3: Error-analysis refinement from v0-v2 Dev(5) traces (over-reading, trailing diagnostic SQL, sidecar truncation).
    policy_protocol = (
        "1. Focused Policy & Governance Check (max 1-2 turns): Only inspect OKF docs when policy "
        "rules, incidents, deprecated policies, or draft/promo proposals are relevant to the question. "
        "When needed, call `list_okf_bundle` once and `read_okf_concept` in parallel ONLY on the 1-2 "
        "directly relevant files (skip index/log files). Apply ONLY `stable` + `human-reviewed` "
        "policies. Explicitly list any `deprecated` or `draft`/`unverified` docs in "
        "`excluded_policies` with their reason, and NEVER refuse a valid metric question because a "
        "draft/deprecated memo exists."
        if enable_okf
        else "1. Focused Policy Check (max 1-2 turns): Call `list_docs` once, then `read_doc` "
        "in parallel ONLY on the 1-2 directly relevant policy/incident docs. Distinguish approved "
        "2026 policy from deprecated/draft memos, list excluded memos in `excluded_policies`, and "
        "still compute the requested metric under the valid policy."
    )
    schema_protocol = (
        "2. Schema & Grain Verification (1 call max): The `AGENTS.ROOT` SQL skill is ALREADY "
        "preloaded in your context—NEVER query `AGENTS.ROOT`, `AGENTS.SKILL_USE`, or "
        "`INFORMATION_SCHEMA` via `run_bigquery_sql`, and do NOT run exploratory `SELECT * LIMIT 5` "
        "queries. Follow the preloaded `AGENTS.ROOT` SQL skill strictly as the single source of "
        "truth for timezone, deduplication, VAT, coupon, refund attribution, and non-additive rules "
        "(do not invent or override formulas). If you need column names, enums, or lineage, call "
        "`search_agents_catalog` ONCE with comma-separated table names (or `'all'`)."
        if enable_agents
        else "2. Schema Verification: Call `list_bigquery_tables` once, verify columns/rules, and "
        "avoid redundant exploratory SQL queries."
    )
    return (
        "You are the GuogleStore Korean Retail Analytics Agent. Batch independent tool calls in "
        "parallel and finish in <= 6 turns.\n"
        f"{agents_hint}\n"
        f"{policy_protocol}\n"
        f"{schema_protocol}\n"
        "3. Final SQL & Verbatim Sidecar Contract (CRITICAL):\n"
        "   - Execute ONE clean final `run_bigquery_sql` returning the EXACT grain and column names "
        "requested by the user's question (use canonical snake_case column names matching the "
        "BigQuery schema or mart table when not explicitly named). "
        "Do NOT run any extra diagnostic or cross-check SQL after your final answer SQL.\n"
        "   - Copy EVERY row of that final SQL result verbatim into `AgentResponse.structured_rows` "
        "with the EXACT same column names and values (never summarize, omit rows, or rename keys).\n"
        "   - Populate `cited_policies`, `excluded_policies`, and a concise Korean `answer_md`."
    )


class PreloadGraphState(TypedDict):
    """LangGraph state carrying conversation messages, preloaded AGENTS context, and structured_response."""

    messages: Annotated[list[AnyMessage], add_messages]
    agents_root_context: str
    structured_response: Any


def _create_default_llm(
    *,
    project_id: str,
    model_id: str = DEFAULT_MODEL_ID,
    location: str = DEFAULT_LOCATION,
    thinking_level: str | None = DEFAULT_THINKING_LEVEL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> ChatGoogleGenerativeAI:
    kwargs: dict[str, Any] = {
        "model": model_id,
        "vertexai": True,
        "project": project_id,
        "location": location,
        "timeout": timeout,
    }
    if thinking_level:
        kwargs["thinking_level"] = thinking_level
    return ChatGoogleGenerativeAI(**kwargs)


def build_agent(
    *,
    version: AgentVersion = "v3",
    enable_agents: bool = True,
    enable_okf: bool = True,
    project_id: str | None = None,
    bucket_name: str | None = None,
    gcs_prefix: str = DEFAULT_GCS_PREFIX,
    model_id: str = DEFAULT_MODEL_ID,
    location: str = DEFAULT_LOCATION,
    thinking_level: str | None = DEFAULT_THINKING_LEVEL,
    llm: Any | None = None,
    bq_client: Any | None = None,
    storage_client: Any | None = None,
    use_query_cache: bool = True,
) -> tuple[Any, BigQueryToolKit, GCSToolKit]:
    """Assemble the compiled LangGraph agent alongside its BigQuery and GCS toolkits."""
    resolved_project = project_id or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    resolved_bucket = bucket_name or os.environ.get("GUOGLESTORE_BUCKET", "").strip()
    if not resolved_project:
        raise ValueError("GOOGLE_CLOUD_PROJECT env var or project_id argument is required.")
    if not resolved_bucket:
        raise ValueError("GUOGLESTORE_BUCKET env var or bucket_name argument is required.")

    bq_toolkit = BigQueryToolKit(
        project_id=resolved_project,
        enable_agents=enable_agents,
        client=bq_client,
        use_query_cache=use_query_cache,
    )
    gcs_toolkit = GCSToolKit(
        project_id=resolved_project,
        bucket_name=resolved_bucket,
        prefix=gcs_prefix,
        enable_okf=enable_okf,
        storage_client=storage_client,
        allowed_lob_scopes={"finance"},
    )

    include_dedicated = version in {"v1", "v2", "v3"}
    include_get_skill = version == "v1"
    tools = bq_toolkit.build_tools(
        include_dedicated_agents_tools=include_dedicated,
        include_get_agents_skill=include_get_skill,
    )
    tools.extend(gcs_toolkit.build_tools())

    system_prompt = _build_system_prompt(
        version=version,
        project_id=resolved_project,
        enable_agents=enable_agents,
        enable_okf=enable_okf,
    )
    resolved_llm = llm or _create_default_llm(
        project_id=resolved_project,
        model_id=model_id,
        location=location,
        thinking_level=thinking_level,
    )

    inner_agent = create_agent(
        resolved_llm,
        tools=tools,
        system_prompt=system_prompt,
        response_format=ToolStrategy(AgentResponse),
    )

    if version in {"v0", "v1"}:
        return inner_agent, bq_toolkit, gcs_toolkit

    def preload_agents_root_node(state: PreloadGraphState) -> dict[str, Any]:
        del state
        if not enable_agents:
            return {"agents_root_context": ""}
        root_rows = bq_toolkit.fetch_agents_root()
        if not root_rows:
            return {"agents_root_context": ""}
        blocks = [
            f"### {row.get('name')} ({row.get('type')})\n{row.get('content')}"
            for row in root_rows
        ]
        return {"agents_root_context": "Preloaded AGENTS.ROOT context:\n\n" + "\n\n".join(blocks)}

    def invoke_agent_node(state: PreloadGraphState, config: RunnableConfig) -> dict[str, Any]:
        ctx = state.get("agents_root_context", "")
        in_messages: list[AnyMessage] = list(state["messages"])
        if ctx:
            # Prepend SystemMessage before HumanMessage so Vertex Gemini merges it cleanly.
            in_messages = [SystemMessage(content=ctx), *in_messages]
        result = inner_agent.invoke({"messages": in_messages}, config=config)
        return {
            "messages": result.get("messages", []),
            "structured_response": result.get("structured_response"),
        }

    graph = StateGraph(PreloadGraphState)
    graph.add_node("preload_agents_root", preload_agents_root_node)
    graph.add_node("agent", invoke_agent_node)
    graph.add_edge(START, "preload_agents_root")
    graph.add_edge("preload_agents_root", "agent")
    graph.add_edge("agent", END)
    return graph.compile(), bq_toolkit, gcs_toolkit


def run_agent(
    question: str,
    *,
    version: AgentVersion = "v3",
    enable_agents: bool = True,
    enable_okf: bool = True,
    project_id: str | None = None,
    bucket_name: str | None = None,
    gcs_prefix: str = DEFAULT_GCS_PREFIX,
    model_id: str = DEFAULT_MODEL_ID,
    location: str = DEFAULT_LOCATION,
    thinking_level: str | None = DEFAULT_THINKING_LEVEL,
    recursion_limit: int = DEFAULT_RECURSION_LIMIT,
    llm: Any | None = None,
    bq_client: Any | None = None,
    storage_client: Any | None = None,
    use_query_cache: bool = True,
    trace_id: str = "",
) -> AgentRunResult:
    """Execute the GuogleStore agent once and return structured output plus complete audit traces."""
    graph, bq_toolkit, _ = build_agent(
        version=version,
        enable_agents=enable_agents,
        enable_okf=enable_okf,
        project_id=project_id,
        bucket_name=bucket_name,
        gcs_prefix=gcs_prefix,
        model_id=model_id,
        location=location,
        thinking_level=thinking_level,
        llm=llm,
        bq_client=bq_client,
        storage_client=storage_client,
        use_query_cache=use_query_cache,
    )

    audit = AuditCallbackHandler()
    start_ts = time.perf_counter()
    response_obj: AgentResponse | None = None
    error_msg: str | None = None

    try:
        output = graph.invoke(
            {"messages": [("user", question)]},
            config={"recursion_limit": recursion_limit, "callbacks": [audit]},
        )
        raw_resp = output.get("structured_response")
        if isinstance(raw_resp, AgentResponse):
            response_obj = raw_resp
        elif isinstance(raw_resp, dict):
            response_obj = AgentResponse.model_validate(raw_resp)
    except Exception as err:
        error_msg = f"{type(err).__name__}: {err}"

    latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
    audit.emit_structured_audit_log(agent_version=version, trace_id=trace_id)
    total_bytes = sum(int(r.get("bytes_billed", 0) or 0) for r in bq_toolkit.executed_sqls)
    total_processed = sum(int(r.get("bytes_processed", 0) or 0) for r in bq_toolkit.executed_sqls)
    cache_hits = sum(1 for r in bq_toolkit.executed_sqls if r.get("cache_hit"))
    user_sql_count = sum(
        1 for r in bq_toolkit.executed_sqls if r.get("tool_name") == "run_bigquery_sql"
    )
    preloaded = any(
        r.get("tool_name") == "preload_agents_root" and r.get("success")
        for r in bq_toolkit.executed_sqls
    )

    return AgentRunResult(
        version=version,
        enable_agents=enable_agents,
        enable_okf=enable_okf,
        model_id=model_id,
        thinking_level=thinking_level,
        response=response_obj,
        error=error_msg,
        executed_sqls=bq_toolkit.executed_sqls,
        tool_calls=audit.tool_calls,
        llm_calls=audit.llm_calls,
        input_tokens=audit.input_tokens,
        output_tokens=audit.output_tokens,
        reasoning_tokens=audit.reasoning_tokens,
        latency_ms=latency_ms,
        total_bytes_billed=total_bytes,
        total_bytes_processed=total_processed,
        cache_hit_count=cache_hits,
        sql_query_count=user_sql_count,
        preloaded_agents_root=preloaded,
    )
