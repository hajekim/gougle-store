# GuogleStore Retail Data & Enterprise Agent Reference (`gougle-store`)

Reference implementation for the 7-part **GuogleStore Korean Retail AI Agent Architecture** series — built on a **Shared Data & Context Foundation (Posts 1–2) + LoB-Specialized Agents (Posts 3–5: Finance/Revenue Analytics LoB; Post 6: Merchandising/QA & VIP CS Operations LoB) + Unified Enterprise Front Door (Gemini Enterprise + A2A) + Vendor-Neutral & Google Cloud Reference Architecture (Post 7)**:

1. **Phase 1 (`phase1_data/`, `dbt_project/`, `okf_bundle/`)** — Posts 1 & 2 (Shared Data & Context Foundation): Deterministic Korean Retail dataset (`guoglestore_raw` 7 tables + `guoglestore_mart` 1 table, `SEED = 20260815`, 925 raw orders / 901 deduped / 1,385 items / 109 returns / 159 mart rows; offline POS 10:00-21:59 KST instant confirmation with `updated_at == ordered_at`, online `updated_at <= 2026-09-30 22:00 KST`, zero timestamp inversions; 3-CTE `UNION ALL` attribution across `ordered_at` / `raw_order_items.confirmed_at` / `completed_date` with Korean VAT Act Art. 29(3), 29(5), 29(7) & 30 `NUMERIC '1.1'` rounding), real `dbt-core==1.12.8` project (`dbt_project/`: `dbt-duckdb==1.12.0` local zero-billing + `dbt-bigquery==1.12.5` isolated live; 1 mart SQL model + 85 data tests incl. 6 `relationships` FK tests) feeding `dbt-labs/agents_schema` BigQuery `AGENTS` catalog (5 tables, 65 columns, 11 lineage edges parsed from `target/manifest.json`), and [OKF v0.3](https://openknowledgeformat.com/) unstructured knowledge bundle (**10 concept docs + 5 navigation files = 15 files**, with `lob_scope` metadata including 2 Ops policies: `policies/supply-recall-settlement-hold.md` and `policies/vip-compensation-coupon.md`) with static `okf_manifest.json` indexing.
2. **Phase 2 (`phase2_agent/`, `eval/`)** — Posts 3 & 4 (Finance / Revenue Analytics LoB Agent): LangChain `1.7.1` + LangGraph `1.3.5` + Vertex AI `gemini-4-hydrogen` (`location="global"`, `thinking_level="medium"`) Read-Only agent (`v0`–`v3`), single-pass BigQuery lexical SQL scanner (`validate_readonly_sql` handling raw-string escapes `r'\''`, depth-1 expression masking before backtick normalization blocking `SUBSTRING((SELECT ...))` and backticked parens, backtick-preserving `_extract_from_block_tables`, TVF `TABLE <ref>`, recursive nested-paren/`JOIN (...)` comma-join unwrapping, domain-scoped `domain:project.ds.tbl`, cross-project/disallowed-dataset qualified routine blocking while allowing BigQuery built-ins like `SAFE.DIVIDE`, global `INFORMATION_SCHEMA` blocking, 17 DML/DDL keywords, `EXTERNAL_QUERY`/`ML.*`/`AI.*`, dataset allowlist, while allowing `EXTRACT(... FROM ...)`), 500MB BigQuery `dry_run` + `maximum_bytes_billed` guardrails, cache-free Eval mode (`use_query_cache=False`, logging `bytes_processed_mb`/`cache_hit_count`), `okf_manifest.json` cold-start caching with `allowed_lob_scopes={"finance"}` (fail-closed on missing/empty `lob_scope` + CRLF frontmatter support), Pydantic `AgentResponse` sidecar, `AuditCallbackHandler`, 2-tier deterministic evaluation harness (Dev 5 + frozen Holdout 3 + unhinted Natural-Language 5, live 80-record / 72-agent-run / 412 LLM API call cache-free results in `eval/results/`: `v3` Dev **100% 5/5** / `1.0` SQL / `-69%` real bytes processed, Holdout `pass@1` **100.0%** / `pass^3` **100.0%** vs `v0` `66.7%`, Exp 2 `combined` **100% 8/8** vs `before_raw` `75.0%` / `-63%` proc, Exp 2B Natural **100% 5/5** with `-64%` real bytes processed and `-49%` latency (`106.1s` → `54.6s`); total `USD 6.71`), and Exp 4 6-arm controlled ablation (`eval/run_rag_vs_okf.py`, `eval/results/rag_vs_okf_summary.md` — `n=4, k=1`, 36 chunks, 24 LLM calls, `USD 0.474`, symmetrical `source=path` headers): Naive Vector RAG **33.3%** contam / **25.0%** pass vs Metadata-Filtered Chunk RAG **0.0%** / **0.0%** vs Filtered Chunk + Notices **0.0%** / **25.0%** vs Chunk-Budget Doc-Dedup (vs Arm 3) **0.0%** / **25.0%** vs Iso-Token Filtered Chunk Top-10 + Notices **0.0%** / **100.0%** (`11.3k` in, `USD 0.083`) vs OKF v0.3 Whole-Doc **0.0%** / **100.0%** (`14.2k` in, `USD 0.097`)).
3. **Phase 3a (`phase3_enterprise/` deployment & A2A)** — Post 5 (Agent Runtime, Cloud Run & Gemini Enterprise Front Door): Dual A2A `v0.3.0 + v1.0` (`a2a-sdk==1.4.1`) ASGI server (`a2a_server.py`, `Dockerfile` with pinned deps, `deploy_cloud_run.sh` defaulting `INCLUDE_LOCAL_FIXTURES=0` and requiring `GUOGLESTORE_BUCKET` for `ops`) with `LOB_PROFILE=finance|ops|ops-executor|all`, dedicated non-LLM `ops-executor` profile serving authenticated `POST /actions/{proposal_id}/decision` and `POST /actions/{proposal_id}/reconcile` (`action="complete"|"cancel"|"retry"`, rejecting stray `execution_receipt` on `retry`, under per-proposal locking + 60s `execution_lease_until` + `attempt_token` CAS + active-lease `409` guard on manual `complete_execution` + lease retention on ambiguous `ReadTimeout`/5xx vs pre-dispatch `ConnectError` release + original `approver` preservation; BOTH `finance` and `ops` profiles return `403`, asymmetric RS256 `PublicKeyJwtApproverVerifier` + HS256 fallback, pure-`cryptography` ES256 Cloud IAP JWKS verification + non-colliding `X-End-User-Authorization` / `X-Approver-Authorization` headers (safely falling through to verified IAP when `Authorization: Bearer` carries a Cloud Run IAM OIDC token) + symmetric maker-checker SoD, 403-before-409 at HTTP and store layers, atomic `APPROVED_EXECUTING`, live-mode fail-closed on missing `SPANNER_INSTANCE_ID` / `ONPREM_ERP_BASE_URL` and `https://` ERP URL enforcement), dataset-scoped BigQuery IAM (`guoglestore-finance-sa`), bucket-scoped GCS IAM, and DB-scoped Spanner FGAC IAM (`guoglestore-ops-sa` `guoglestore_ops_proposer` vs `guoglestore-ops-exec-sa` `guoglestore_ops_executor`), shared Ops LoB agent (`ops_agent.py` with zero hardcoded policy caps/roles/paths in schema/docstrings/card, `OKF_ALLOW_LOCAL_FALLBACK=0` fail-closed even on empty `GUOGLESTORE_BUCKET`, `read_ops_okf_policy` rejecting `deprecated`/`draft`/`unverified`/`is_stale`, plus symmetric Blast Radius `supplier_id` & `customer_ids` cohort guards), dual-LoB Vertex AI Agent Engine `A2aAgent` deployer (`deploy_agent_engine_a2a.py --lob-profile finance|ops`, no ADK required), ADK `BaseAgent`/`AdkApp` wrapper reference (`adk_wrapper_reference.py`), Gemini Enterprise Discovery Engine dual-LoB registrar (`register_gemini_enterprise.py`), and production separate LoB Agent Cards (`finance_agent_card.json` & `ops_agent_card.json`).
4. **Phase 3b (`phase3_enterprise/` graph, HITL & Exp 3 LoB Eval)** — Post 6 (Merchandising/QA & VIP CS Operations LoB Agent): Live **Cloud Spanner Enterprise** (`guoglestore-graph / guoglestore`) 10-table Graph DDL (M:N `ProductComponents` + `CREATE PROPERTY GRAPH` + `ActionProposals` with `DEFAULT ('PENDING_APPROVAL')`, `CHECK` constraints, `APPROVED_EXECUTING`, `execution_lease_until`, and `attempt_token`), Fine-Grained Access Control DDL (`spanner_fgac.sql`: column-level `INSERT` for `guoglestore_ops_proposer` excluding `status`/`approver`/`execution_receipt` vs `guoglestore_ops_executor` status-transition & execution-lease `UPDATE`), parameterized bidirectional ISO GQL Blast Radius query (`deploy_spanner_graph.py`, `spanner_live.py` — August KST online VIP cohort: `12` orders / `12` VIP customers), zero-billing local `networkx==3.7` verification engine (`local_graph_engine.py`, per-tuple GQL-isomorphic inner join), CQRS Write Plane + persistent LangGraph checkpointer (`SqliteSaver`/`PostgresSaver` backed by `psycopg_pool.ConnectionPool` with live-mode fail-fast for `build_hitl_action_graph`, while `a2a_server.py` persists `ActionProposals` directly to Spanner OLTP) + `interrupt()` HITL `action_subgraph.py` with RS256/HS256 JWT verification, symmetric maker-checker SoD, `VIP_COUPON_MAX_TOTAL_BUDGET_KRW = 5_000_000`, and atomic Claim-before-Execute (`APPROVED_EXECUTING` + 60s execution lease + `attempt_token` CAS -> executor -> `APPROVED_EXECUTED` / `REJECTED`, releasing the lease only on definite pre-dispatch errors), plus the leakage-free Exp 3 Cross-LoB Router & Ops LoB evaluation suite (`eval/run_lob_eval.py` `--mode local|live`, `eval/results/lob_eval_summary.md` — real Vertex AI Global per-model list rates: `gemini-4-hydrogen` Exp 3A Router **12/12** incl. **3/3** OOS refusal `6.38s` `USD 0.061`, `gemini-4-neon` Exp 3B Ops **6/6** `39.70s` `USD 0.383` / **0.0% Unauthorized Write**, combined 18Q `USD 0.444`).
5. **Reference Architecture Synthesis (`docs/assets/07a-*.svg`, `docs/assets/07b-*.svg`)** — [Post 7 (Vendor-Neutral Enterprise AI Agent Reference Architecture & Google Cloud Mapping)](https://haje.dev/data/2026/12/22/guoglestore-07-reference-architecture-google-cloud/): 5-layer vendor-neutral blueprint, 9-area (10-service) Google Cloud mapping, System Instruction vs Code vs IAM responsibility matrix, and staged adoption roadmap.

## Architecture Overview

![Vendor-Neutral Enterprise AI Agent Reference Architecture](docs/assets/07a-vendor-neutral-enterprise-agent-architecture.svg)

![Google Cloud Reference Architecture](docs/assets/07b-google-cloud-reference-architecture.svg)

### Google Cloud Services Mapping (9 Areas / 10 Services)

| Layer | Google Cloud Service | Role in GuogleStore | Local Zero-Billing Fallback |
| :--- | :--- | :--- | :--- |
| Structured Data & Metadata | **BigQuery** | `guoglestore_raw` (7 tables), `guoglestore_mart` (1 table built via `dbt-bigquery`), dbt `AGENTS` catalog (5 tables from `target/manifest.json`), 500MB `dry_run` + `maximum_bytes_billed` guardrail | `dbt-duckdb==1.12.0` local mart build + 85 data tests + `sync_agents_schema.py --dry-run-dir` JSONL |
| Unstructured Knowledge | **Cloud Storage** | OKF v0.3 bundle (15 files) + static `okf_manifest.json` index with `lob_scope` filtering | Local `okf_bundle/` directory + `generated/okf_manifest.json` |
| LLM & Embeddings | **Vertex AI** | 3-tier Gemini 4 (`location="global"`: `gemini-4-hydrogen` Exp 3A Router default / online `LOW` target & Finance `MEDIUM`, `gemini-4-neon` Ops) + `gemini-embedding-001` (Exp 4 RAG baseline) | Deterministic mock LLM & local evaluation harness (`--mode local`, 63 pytest unit tests) |
| Containerized Runtime | **Cloud Run** | Dual A2A `v0.3.0 + v1.0` ASGI servers (`guoglestore-finance-a2a`, `guoglestore-ops-a2a`) + dedicated non-LLM `ops-executor` via `LOB_PROFILE` | Local `uvicorn` ASGI server (`127.0.0.1:8080`) |
| Managed Agent Runtime | **Vertex AI Agent Engine** | Managed `A2aAgent` runtime (`guoglestore-a2a-agent-engine`, no ADK required; optional `adk_wrapper_reference.py`) | Local `uvicorn` A2A server / direct LangGraph execution |
| Build & Image Hosting | **Cloud Build & Artifact Registry** | Container builds and versioned image hosting for Cloud Run A2A deployments | Local `uv` Python 3.13 environment + `pytest` |
| Enterprise Front Door | **Gemini Enterprise (Discovery Engine)** | Unified enterprise chat UI and A2A registry (`GuogleStore Finance Agent`, `GuogleStore Ops Agent`) | Local A2A JSON-RPC client + `eval/run_lob_eval.py --mode local` router |
| Operational Graph & OLTP | **Cloud Spanner Enterprise** | Spanner Graph (`CREATE PROPERTY GRAPH` + ISO GQL Blast Radius) and `ActionProposals` CQRS Write Plane | `networkx==3.7` (`local_graph_engine.py`) + thread-safe SQLite store |
| Identity & Access Isolation | **IAM** | Dedicated LoB custom service accounts (`guoglestore-finance-sa` dataset-scoped BQ + bucket GCS, `guoglestore-ops-sa` DB-scoped Spanner FGAC column-level `INSERT` `guoglestore_ops_proposer` + bucket OKF, `guoglestore-ops-exec-sa` `guoglestore_ops_executor`) + Discovery Engine `roles/run.invoker` | Local RS256/HS256 JWT RBAC, maker-checker SoD & `LOB_PROFILE` isolation tests |

## Start with a Coding Agent (No Blog Reading Required)

Clone this repository and open it with your coding agent (Google Antigravity, Claude Code, Codex, or Cursor). `AGENTS.md` (with a `CLAUDE.md` pointer for Claude Code) provides a self-contained operating manual organized into **3 progressive adoption levels** so you do not need Spanner, Terraform, or HITL infrastructure on Day 1:

| Level | Scope | Cloud Cost | Starter Prompt for Your Coding Agent |
| :--- | :--- | :--- | :--- |
| **Level 1: Local Zero-Billing** | Generate data, run `dbt-duckdb` (86 nodes), validate OKF v0.3, run all 63 unit & red-team tests, start local A2A server | `0 KRW` | `"AGENTS.md를 읽고 Level 1 로컬 무과금 설치·dbt 빌드·OKF 검증·63개 pytest를 전부 실행해 결과를 요약해 줘."` |
| **Level 2: Finance LoB on GCP** | Adapt schema/policies to your own BigQuery dataset + GCS OKF bucket and deploy a read-only Finance LoB Cloud Run service | Low (pay-per-use) | `"AGENTS.md의 Task Playbook A·B를 따라 내 BigQuery 데이터셋(<PROJECT_ID>.<DATASET>)과 정책 문서로 Finance LoB만 먼저 커스터마이징하고 로컬 테스트 통과까지 맞춰 줘."` |
| **Level 3: Full Enterprise (Ops + HITL + IaC)** | Add Spanner Enterprise Graph, FGAC proposer/executor split, RS256/IAP Maker-Checker SoD, ERP webhook, and Terraform | Paid (Spanner Enterprise) | `"AGENTS.md의 Level 3 배포 순서와 infra/terraform/README.md를 기준으로 dev.tfvars 플랜을 먼저 검증하고, 필요한 시크릿·DDL 체크리스트를 정리해 줘."` |

## Quickstart (Local Zero-Billing Verification — All 3 Phases)

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e ".[dbt-local]"

# Phase 1: Generate deterministic CSVs, 5 raw docs, and expected ground truth
.venv/bin/python phase1_data/generate_data.py --out-dir generated

# Phase 1: Build mart_retail_net_revenue_monthly + run 85 dbt data tests locally via DuckDB (zero billing)
.venv/bin/dbt build --project-dir dbt_project --profiles-dir dbt_project --target duckdb

# Phase 1: Validate OKF v0.3 bundle and emit static okf_manifest.json
.venv/bin/python phase1_data/validate_okf.py okf_bundle \
  --require-all-tiers \
  --manifest-out generated/okf_manifest.json

# Phase 1: Parse dbt target/manifest.json + skill Markdown and export BigQuery AGENTS JSONL locally
.venv/bin/python phase1_data/sync_agents_schema.py --dry-run-dir generated/agents_jsonl

# Run ALL 63 local zero-billing unit tests across Phase 1 (incl. dbt parity), Phase 2, Phase 3, Exp 3 LoB Eval, Exp 4 RAG vs OKF, and Security Red-Team
.venv/bin/python -m pytest tests/ -v
```

## Google Cloud Deployment & Live Verification

Set environment variables directly, or copy `.env.example` to `.env` and export it in your shell (`set -a && source .env && set +a`; Python scripts read `os.environ` directly):

```bash
export GOOGLE_CLOUD_PROJECT=<PROJECT_ID>
export GUOGLESTORE_BUCKET=<BUCKET>

# Phase 1: Deploy BigQuery (raw, mart, AGENTS) + GCS (docs, okf_bundle, okf_manifest.json) + smoke tests
# Add --run-dbt to materialize mart via isolated dbt-bigquery instead of fast-path CSV bootstrap
.venv/bin/python phase1_data/deploy_gcp.py --run-dbt

# Phase 2, Exp 3 & Exp 4: Run live 3-tier Vertex AI Gemini 4 (location="global") evaluation suites
# (gemini-4-hydrogen Finance MEDIUM / Exp 3A Router, gemini-4-neon Exp 3B Ops)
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
| **HITL Checkpointer & Task Store** | Durable `SqliteSaver` / `PostgresSaver` (`create_hitl_checkpointer` backed by `psycopg_pool.ConnectionPool` with live-mode fail-fast for `build_hitl_action_graph`, with `langgraph-checkpoint-postgres` + `psycopg[binary,pool]` bundled in `Dockerfile`) + Spanner OLTP `ActionProposals` used directly by `a2a_server.py` (column-level FGAC `INSERT`, atomic `APPROVED_EXECUTING` + 60s `execution_lease_until` + `attempt_token` CAS + active-lease `409` guard + lease retention on ambiguous `ReadTimeout`/5xx vs pre-dispatch `ConnectError` release, `POST /actions/{id}/reconcile` supporting `complete`/`cancel`/`retry`) + dedicated `LOB_PROFILE=ops-executor` with RS256/HS256 JWT RBAC & pure-`cryptography` ES256 Cloud IAP / non-colliding `X-End-User-Authorization` `proposed_by` symmetric maker-checker SoD (`InMemoryTaskStore` for A2A tasks) | Multi-replica Cloud SQL PostgreSQL `PostgresSaver` (wired in `infra/terraform/main.tf` with PITR `backup_configuration`, pinned Cloud SQL Auth Proxy v2 `--auto-iam-authn` sidecar, `ENCRYPTED_ONLY` SSL, `cloudsql.iam_authentication = "on"`, and `roles/cloudsql.instanceUser` when deploying interrupt-based LangGraph flows) + persistent A2A task store + IdP OIDC JWKS rotation |
| **External Action Execution** | Deterministic `StubActionExecutor` (`EXEC-{proposal_id}`) for local/CI + pluggable `https://`-enforced `HttpErpActionExecutor` (`ONPREM_ERP_BASE_URL`, `Idempotency-Key`, `X-Trace-Id`, live-mode fail-closed) & `ApproverAuthVerifier` protocol | Verified IdP RS256/JWKS approver claims + Slack/ServiceNow approval UI + live on-prem/cloud ERP webhooks over Direct VPC Egress with Saga compensation |
| **Data Scale & Ingestion** | Deterministic synthetic retail fixture (`SEED = 20260815`, 925 raw orders / 901 deduped, 159 mart rows, full-refresh dbt table) | Partitioned/clustered incremental dbt models + CDC/Datastream/PubSub streaming ingestion from on-prem/cloud OLTP |
| **Observability & IaC** | Structured Cloud Logging JSON audit (`AuditCallbackHandler.emit_structured_audit_log`), in-process rate limiting (`429`), non-root `Dockerfile`, zero-billing CI (`.github/workflows/ci.yml`), and hybrid prod/dev Terraform blueprint (`infra/terraform/`) | OpenTelemetry -> Cloud Trace/Monitoring + Cloud Armor WAF + managed multi-env Terraform state + streaming A2A |
