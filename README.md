# GuogleStore Retail Data & Enterprise Agent Reference (`gougle-store`)

Reference implementation for the 7-part **GuogleStore Korean Retail AI Agent Architecture** series — built on a **Shared Data & Context Foundation (Posts 1–2) + LoB-Specialized Agents (Posts 3–5: Finance/Revenue Analytics LoB; Post 6: Merchandising/QA & VIP CS Operations LoB) + Unified Enterprise Front Door (Gemini Enterprise + A2A) + Vendor-Neutral & Google Cloud Reference Architecture (Post 7)**:

1. **Phase 1 (`phase1_data/`, `dbt_project/`, `okf_bundle/`)** — Posts 1 & 2 (Shared Data & Context Foundation): Deterministic Korean Retail dataset (`guoglestore_raw` 7 tables + `guoglestore_mart` 1 table, `SEED = 20260815`), real `dbt-core==1.12.8` project (`dbt_project/`: `dbt-duckdb==1.12.0` local zero-billing + `dbt-bigquery==1.12.5` isolated live; 1 mart SQL model + 86 data tests incl. 6 `relationships` FK tests) feeding `dbt-labs/agents_schema` BigQuery `AGENTS` catalog (5 tables, 64 columns, 11 lineage edges parsed from `target/manifest.json`), and OKF v0.3 unstructured knowledge bundle (**10 concept docs + 5 navigation files = 15 files**, with `lob_scope` metadata including 2 Ops policies: `policies/supply-recall-settlement-hold.md` and `policies/vip-compensation-coupon.md`) with static `okf_manifest.json` indexing.
2. **Phase 2 (`phase2_agent/`, `eval/`)** — Posts 3 & 4 (Finance / Revenue Analytics LoB Agent): LangChain `1.7.1` + LangGraph `1.3.5` + Vertex AI `gemini-3.8-flash` (`location="global"`) Read-Only agent (`v0`–`v3`), 500MB BigQuery `dry_run` + `maximum_bytes_billed` guardrails, `okf_manifest.json` cold-start caching, Pydantic `AgentResponse` sidecar, `AuditCallbackHandler`, 2-tier deterministic evaluation harness (Dev 5 + frozen Holdout 3, 70-record live results in `eval/results/eval_summary.md`), and Exp 4 Naive Vector RAG vs OKF v0.3 live A/B comparison (`eval/run_rag_vs_okf.py`, `eval/results/exp4_rag_vs_okf.json`, `eval/results/rag_vs_okf_summary.md` — Naive RAG **33.3%** Top-3 contamination / **50.0%** governance pass vs OKF v0.3 **0.0%** contamination / **100.0%** pass, `USD 0.053`).
3. **Phase 3a (`phase3_enterprise/` deployment & A2A)** — Post 5 (Agent Runtime, Cloud Run & Gemini Enterprise Front Door): Dual A2A `v0.3.0 + v1.0` (`a2a-sdk==1.4.1`) ASGI server (`a2a_server.py`, `Dockerfile`, `deploy_cloud_run.sh`) with `LOB_PROFILE=finance|ops|all` for dual Cloud Run deployment (`guoglestore-finance-a2a` with dedicated custom SA `guoglestore-finance-sa` & `guoglestore-ops-a2a` with dedicated custom SA `guoglestore-ops-sa` via `--service-account`), shared Ops LoB agent (`ops_agent.py`), dual-LoB Vertex AI Agent Engine `A2aAgent` deployer (`deploy_agent_engine_a2a.py --lob-profile finance|ops`, no ADK required), ADK `BaseAgent`/`AdkApp` wrapper reference (`adk_wrapper_reference.py` for `adkAgentDefinition`), Gemini Enterprise Discovery Engine dual-LoB registrar (`register_gemini_enterprise.py` registering `GuogleStore Finance Agent` & `GuogleStore Ops Agent`, `gemini_enterprise_agent_card.json`), and production separate LoB Agent Cards (`finance_agent_card.json` & `ops_agent_card.json` with explicit Non-goals and isolated OAuth scopes).
4. **Phase 3b (`phase3_enterprise/` graph, HITL & Exp 3 LoB Eval)** — Post 6 (Merchandising/QA & VIP CS Operations LoB Agent): Live **Cloud Spanner Enterprise** (`guoglestore-graph / guoglestore`) Graph DDL (`CREATE PROPERTY GRAPH` + `SharedComponents` `COMP-BATT-L9`) & bidirectional ISO GQL Blast Radius query (`deploy_spanner_graph.py`, `spanner_live.py` — 0 DDL/GQL errors, 100% match with NetworkX), zero-billing local `networkx==3.7` verification engine (`local_graph_engine.py`), CQRS Write Plane + LangGraph `interrupt()` HITL `action_subgraph.py` (live OLTP `ActionProposals` via `SpannerActionProposalStore` + thread-safe local SQLite fallback; Slack approval notifications remain design-only) with non-LLM deterministic executor, Approver RBAC (`APPROVER_ROLES_BY_ACTION`), policy cap enforcement (`50,000,000 KRW` hold / `50,000 KRW` VIP coupon), and `policy_ref` / `trace_id` audit fields, plus the Exp 3 Cross-LoB Router & Ops LoB evaluation suite (`eval/routing_queries.yaml` (10), `eval/lob_ops_queries.yaml` (6), `eval/run_lob_eval.py` `--mode local|live`, `eval/results/exp3_lob_routing_ops.json`, `eval/results/lob_eval_summary.md` — 3-tier live Gemini models: `gemini-4-hydrogen` Exp 3A Router **10/10** `4.03s` `USD 0.026`, `gemini-3.8-flash` Finance LoB, `gemini-4-neon` Exp 3B Ops **6/6** `27.28s` `USD 0.097` / **0.0% Unauthorized Write**, combined Exp 3 `USD 0.12`, estimated at uniform Gemini 3.8 Flash reference rates `$0.75/$3.75` per 1M tokens).
5. **Reference Architecture Synthesis (`docs/assets/07a-*.svg`, `docs/assets/07b-*.svg`)** — [Post 7 (Vendor-Neutral Enterprise AI Agent Reference Architecture & Google Cloud Mapping)](https://hajekim.github.io/data/2026/12/22/guoglestore-07-reference-architecture-google-cloud/): 5-layer vendor-neutral blueprint, 9-service Google Cloud mapping, System Instruction vs Code vs IAM responsibility matrix, and staged adoption roadmap.

## Architecture Overview

![Vendor-Neutral Enterprise AI Agent Reference Architecture](docs/assets/07a-vendor-neutral-enterprise-agent-architecture.svg)

![Google Cloud Reference Architecture](docs/assets/07b-google-cloud-reference-architecture.svg)

### Google Cloud Services Mapping (9 Services)

| Layer | Google Cloud Service | Role in GuogleStore | Local Zero-Billing Fallback |
| :--- | :--- | :--- | :--- |
| Structured Data & Metadata | **BigQuery** | `guoglestore_raw` (7 tables), `guoglestore_mart` (1 table built via `dbt-bigquery`), dbt `AGENTS` catalog (5 tables from `target/manifest.json`), 500MB `dry_run` + `maximum_bytes_billed` guardrail | `dbt-duckdb==1.12.0` local mart build + 86 data tests + `sync_agents_schema.py --dry-run-dir` JSONL |
| Unstructured Knowledge | **Cloud Storage** | OKF v0.3 bundle (15 files) + static `okf_manifest.json` index with `lob_scope` filtering | Local `okf_bundle/` directory + `generated/okf_manifest.json` |
| LLM & Embeddings | **Vertex AI** | 3-tier Gemini (`location="global"`: `gemini-3.8-flash` Finance, `gemini-4-neon` Ops, `gemini-4-hydrogen` Router) + `gemini-embedding-001` (Exp 4 RAG baseline) | Deterministic mock LLM & local evaluation harness (`--mode local`, 47 pytest unit tests) |
| Containerized Runtime | **Cloud Run** | Dual A2A `v0.3.0 + v1.0` ASGI servers (`guoglestore-finance-a2a`, `guoglestore-ops-a2a`) via `LOB_PROFILE` | Local `uvicorn` ASGI server (`127.0.0.1:8080`) |
| Managed Agent Runtime | **Vertex AI Agent Engine** | Managed `A2aAgent` runtime (`guoglestore-a2a-agent-engine`, no ADK required; optional `adk_wrapper_reference.py`) | Local `uvicorn` A2A server / direct LangGraph execution |
| Build & Image Hosting | **Cloud Build & Artifact Registry** | Container builds and versioned image hosting for Cloud Run A2A deployments | Local `uv` Python 3.13 environment + `pytest` |
| Enterprise Front Door | **Gemini Enterprise (Discovery Engine)** | Unified enterprise chat UI and A2A registry (`GuogleStore Finance Agent`, `GuogleStore Ops Agent`) | Local A2A JSON-RPC client + `eval/run_lob_eval.py --mode local` router |
| Operational Graph & OLTP | **Cloud Spanner Enterprise** | Spanner Graph (`CREATE PROPERTY GRAPH` + ISO GQL Blast Radius) and `ActionProposals` CQRS Write Plane | `networkx==3.7` (`local_graph_engine.py`) + thread-safe SQLite store |
| Identity & Access Isolation | **IAM** | Dedicated LoB custom service accounts (`guoglestore-finance-sa` Read-Only, `guoglestore-ops-sa` Write Plane) + Discovery Engine `roles/run.invoker` | Local `APPROVER_ROLES_BY_ACTION` RBAC & `LOB_PROFILE` isolation tests |

## Quickstart (Local Zero-Billing Verification — All 3 Phases)

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e ".[dbt-local]"

# Phase 1: Generate deterministic CSVs, 5 raw docs, and expected ground truth
.venv/bin/python phase1_data/generate_data.py --out-dir generated

# Phase 1: Build mart_retail_net_revenue_monthly + run 86 dbt data tests locally via DuckDB (zero billing)
.venv/bin/dbt build --project-dir dbt_project --profiles-dir dbt_project --target duckdb

# Phase 1: Validate OKF v0.3 bundle and emit static okf_manifest.json
.venv/bin/python phase1_data/validate_okf.py okf_bundle \
  --require-all-tiers \
  --manifest-out generated/okf_manifest.json

# Phase 1: Parse dbt target/manifest.json + skill Markdown and export BigQuery AGENTS JSONL locally
.venv/bin/python phase1_data/sync_agents_schema.py --dry-run-dir generated/agents_jsonl

# Run ALL 47 local zero-billing unit tests across Phase 1 (incl. dbt parity), Phase 2, Phase 3, Exp 3 LoB Eval, Exp 4 RAG vs OKF, and Security Red-Team
.venv/bin/python -m pytest tests/ -v
```

## Google Cloud Deployment & Live Verification

Set environment variables (or copy `.env.example` to `.env`):

```bash
export GOOGLE_CLOUD_PROJECT=<PROJECT_ID>
export GUOGLESTORE_BUCKET=<BUCKET>

# Phase 1: Deploy BigQuery (raw, mart, AGENTS) + GCS (docs, okf_bundle, okf_manifest.json) + smoke tests
# Add --run-dbt to materialize mart via isolated dbt-bigquery instead of fast-path CSV bootstrap
.venv/bin/python phase1_data/deploy_gcp.py --run-dbt

# Phase 2, Exp 3 & Exp 4: Run live 3-tier Vertex AI (location="global") evaluation suites
# (gemini-3.8-flash Finance, gemini-4-hydrogen Exp 3A Router, gemini-4-neon Exp 3B Ops)
.venv/bin/python eval/run_eval.py --help
.venv/bin/python eval/run_lob_eval.py --mode local  # or --mode live
.venv/bin/python eval/run_rag_vs_okf.py --mode local  # or --mode live

# Phase 3: Start local A2A v0.3.0+v1.0 ASGI server (set LOB_PROFILE=finance|ops|all; see phase3_enterprise/README.md for dual Cloud Run & Gemini Enterprise)
LOB_PROFILE=all .venv/bin/uvicorn phase3_enterprise.a2a_server:create_a2a_asgi_app --factory --host 127.0.0.1 --port 8080
```

## Reference vs. Production Boundaries

This repository is intentionally designed as a **zero-billing locally reproducible reference architecture** with verified live Google Cloud integration. When promoting to a multi-team production enterprise environment, replace the following intentional reference simplifications:

| Area | Reference Implementation (This Repo) | Production Replacement Target |
| :--- | :--- | :--- |
| **End-User Identity & RLS** | Dedicated LoB Service Accounts (`guoglestore-finance-sa`, `guoglestore-ops-sa`) + dataset allowlist & parameterized SQL in `tools_bq.py` | End-user OAuth 2.0 3LO / OIDC JWT delegation + BigQuery Authorized Views, Row-Level Security (RLS), and Column Policy Tags (CLS) |
| **HITL Checkpointer & Task Store** | LangGraph `MemorySaver` + `InMemoryTaskStore` + Spanner OLTP (or local `:memory:` SQLite fallback) | Durable `PostgresSaver` / Cloud Spanner checkpointer + persistent A2A task store across Cloud Run replicas |
| **External Action Execution** | Deterministic `StubActionExecutor` (`EXEC-{proposal_id}`) for local/CI + pluggable `HttpErpActionExecutor` (`ONPREM_ERP_BASE_URL`, `Idempotency-Key`, `X-Trace-Id`) & `ApproverAuthVerifier` protocol | Verified IdP JWT approver claims + Slack/ServiceNow approval UI + live on-prem/cloud ERP webhooks over Direct VPC Egress with Saga compensation |
| **Data Scale & Ingestion** | Deterministic synthetic retail fixture (`SEED = 20260815`, 921 raw orders, 160 mart rows, full-refresh dbt table) | Partitioned/clustered incremental dbt models + CDC/Datastream/PubSub streaming ingestion from on-prem/cloud OLTP |
| **Observability & IaC** | Structured Cloud Logging JSON audit (`AuditCallbackHandler.emit_structured_audit_log`), in-process rate limiting (`429`), non-root `Dockerfile`, zero-billing CI (`.github/workflows/ci.yml`), and hybrid prod/dev Terraform blueprint (`infra/terraform/`) | OpenTelemetry -> Cloud Trace/Monitoring + Cloud Armor WAF + managed multi-env Terraform state + streaming A2A |
