# AGENTS.md — Coding Agent Operating Manual (`gougle-store`)

This repository is self-contained: a coding agent can verify locally, customize for a new domain, or deploy to Google Cloud without reading external blog posts.

---

## 1. Choose Your Adoption Level First

Do NOT provision Level 3 resources (Cloud Spanner Enterprise, Dedicated HITL Executor, Cloud SQL, Terraform) unless the user explicitly asks for them.

| Level | Goal | Cloud Cost | What You Need |
| :--- | :--- | :--- | :--- |
| **Level 1: Local Zero-Billing** | Reproduce full data, dbt, OKF v0.3, LangGraph, A2A, Graph, HITL, and security tests locally | `0 KRW` | Python 3.13 + `uv` (no GCP account required) |
| **Level 2: Finance LoB on GCP** | Run read-only analytics agent over BigQuery `AGENTS` + GCS `OKF v0.3` + Vertex AI + Cloud Run | Low (BQ/GCS/Vertex pay-per-use) | `GOOGLE_CLOUD_PROJECT`, `GUOGLESTORE_BUCKET`, authenticated `gcloud` / ADC |
| **Level 3: Full Enterprise (Ops + HITL + IaC)** | Add live Spanner Enterprise Graph, FGAC proposer/executor split, RS256/IAP SoD, ERP webhook, Gemini Enterprise, Terraform | Paid (Spanner Enterprise ~USD 3/day per 100 PU) | Level 2 + Spanner Enterprise + Secret Manager + optional VPC/ERP/IAP |

---

## 2. Canonical Commands

### Level 1 — Full Local Zero-Billing Setup & Verification
```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e ".[dbt-local]"

.venv/bin/python phase1_data/generate_data.py --out-dir generated
.venv/bin/dbt build --project-dir dbt_project --profiles-dir dbt_project --target duckdb
.venv/bin/python phase1_data/validate_okf.py okf_bundle --require-all-tiers --manifest-out generated/okf_manifest.json
.venv/bin/python phase1_data/sync_agents_schema.py --dry-run-dir generated/agents_jsonl
.venv/bin/python -m pytest tests/ -v
```

### Local A2A Server & Local Evals (`0 KRW`)
```bash
LOB_PROFILE=all .venv/bin/uvicorn phase3_enterprise.a2a_server:create_a2a_asgi_app --factory --host 127.0.0.1 --port 8080
.venv/bin/python eval/run_lob_eval.py --mode local
.venv/bin/python eval/run_rag_vs_okf.py --mode local
```

### Level 2 — Deploy Finance Data & Knowledge to GCP
```bash
cp .env.example .env  # fill GOOGLE_CLOUD_PROJECT and GUOGLESTORE_BUCKET
set -a && source .env && set +a  # Python scripts read os.environ directly (no python-dotenv)

# Bootstrap BigQuery (guoglestore_raw, guoglestore_mart, AGENTS) + GCS (docs, okf_bundle, okf_manifest.json)
# Pass --run-dbt to build mart via isolated dbt-bigquery (requires google-genai<3.0.0 so run via uvx)
.venv/bin/python phase1_data/deploy_gcp.py --run-dbt

# Deploy read-only Finance LoB Cloud Run A2A service
CLOUD_RUN_SERVICE=guoglestore-finance-a2a LOB_PROFILE=finance bash phase3_enterprise/deploy_cloud_run.sh
```

### Level 3 — Live Spanner Graph, Separated Ops/Executor & Terraform Order
Follow this exact order to avoid IAM/DDL bootstrap failures:
1. Run Level 2 (`phase1_data/deploy_gcp.py --run-dbt`) so BigQuery datasets exist before dataset-level IAM bindings.
2. Provision Spanner Enterprise (`guoglestore-graph / guoglestore`) and apply DDL in order:
   `phase3_enterprise/spanner_graph_schema.sql` -> `phase3_enterprise/spanner_fgac.sql` -> `phase3_enterprise/deploy_spanner_graph.py`.
3. Populate Secret Manager versions (`onprem_erp_token`, `hitl_jwt_public_key` or `hitl_jwt_public_keys`) before enabling `ops-executor`.
4. Deploy separated services via `phase3_enterprise/deploy_cloud_run.sh` (`LOB_PROFILE=ops` and `LOB_PROFILE=ops-executor`) or 2-phase `infra/terraform/` (see `infra/terraform/README.md`).
5. Optional: register Finance and Ops services in Gemini Enterprise via `phase3_enterprise/register_gemini_enterprise.py --lob-profile finance|ops --cloud-run-url <CLOUD_RUN_URL> --app-id <APP_ID>`.
6. Cost hygiene: delete idle Spanner Enterprise instances when finished (`gcloud spanner instances delete guoglestore-graph --project=<PROJECT_ID> --quiet`).

---

## 3. Task Playbooks (Where to Edit for Common Requests)

### A. Adapt Finance LoB to Your Own Company Schema & Metrics (Fork & Adapt)
1. Replace synthetic fixtures (`phase1_data/generate_data.py`) or point `dbt_project/models/sources.yml` to your BigQuery raw datasets.
2. Update mart SQL and schema tests in `dbt_project/models/marts/` and domain skill prose in `dbt_project/agents/guoglestore_retail_analyst.md`.
3. Update dataset allowlists across `phase2_agent/tools_bq.py` (`allowed_datasets` in `validate_readonly_sql` and `datasets` in `BigQueryToolKit._allowed_datasets`), `phase3_enterprise/deploy_cloud_run.sh` (`BQ_ALLOWED_DATASETS`), and `infra/terraform/main.tf` (dataset IAM bindings), plus system prompt/card metadata in `phase2_agent/agent.py` & `phase3_enterprise/finance_agent_card.json`.
4. Replace policy/metric docs under `okf_bundle/` (keep valid OKF v0.3 frontmatter with non-empty `lob_scope`), run `phase1_data/validate_okf.py`, and update `eval/dev_queries.yaml` + `eval/holdout_queries.yaml`.
5. Run the Level 1 verification commands and ensure `dbt build` + `pytest` pass.

### B. Add or Update an OKF v0.3 Policy / Incident Document
1. Add/edit Markdown under `okf_bundle/{policies,metrics,tables}/` with required YAML frontmatter: `title`, `status` (`draft|stable|deprecated`), `stale_after` (`YYYY-MM-DD`, required under `policies/` & `metrics/`), `generated.{at,by}`, `verified.{at,by}` (human approval uses `human:<role>` and `verified.at >= generated.at`), `lob_scope` (non-empty list such as `["finance"]`, `["ops_md_qa"]`, `["ops_vip_cs"]`), and `superseded_by` if `deprecated`.
2. Update the parent directory `index.md` (no frontmatter) and prepend a dated entry to `okf_bundle/log.md` (newest-first, no frontmatter).
3. Validate and regenerate manifest: `.venv/bin/python phase1_data/validate_okf.py okf_bundle --manifest-out generated/okf_manifest.json` (add `--require-all-tiers` only when preserving all 3 demo tiers).

### C. Add or Modify a HITL Operational Action / Policy Cap
1. Update the authoritative policy Markdown in `okf_bundle/policies/` (`status: stable`, `verified.by: human:...`).
2. Update deterministic code caps, RBAC roles (`APPROVER_ROLES_BY_ACTION`, `CROSS_ENTITY_SETOFF_APPROVER_ROLES`), and `ActionType` enum in `phase3_enterprise/action_subgraph.py`.
3. Mirror any `ActionType` `CHECK` constraint changes in `phase3_enterprise/spanner_graph_schema.sql` and `ActionProposalStore` SQLite DDL (`action_subgraph.py`).
4. Wire the proposal tool in `phase3_enterprise/ops_agent.py` (never hardcode policy amounts/roles in prompts or Agent Cards; require in-turn evidence + policy read).
5. Add regression assertions in `tests/test_phase3_local.py` and `tests/test_security_redteam.py` (including policy-to-code parity checks).

### D. Run or Extend Evaluations
- Finance Eval (Exp 1 / 2 / 2B): `eval/dev_queries.yaml`, `eval/holdout_queries.yaml`, `eval/natural_queries.yaml`, runner `eval/run_eval.py` (`use_query_cache=False`).
- Cross-LoB Router & Ops Eval (Exp 3A / 3B): `eval/routing_queries.yaml`, `eval/lob_ops_queries.yaml`, runner `eval/run_lob_eval.py --mode local|live`.
- RAG vs OKF 6-Arm Ablation (Exp 4): `eval/run_rag_vs_okf.py --mode local|live`.

---

## 4. Repository Map

| Path | Responsibility | Key Files / Entry Points |
| :--- | :--- | :--- |
| `phase1_data/` | Deterministic dataset, `AGENTS` catalog sync, OKF validator, GCP bootstrap | `generate_data.py`, `sync_agents_schema.py`, `validate_okf.py`, `deploy_gcp.py` |
| `dbt_project/` | Real `dbt-core==1.12.8` project (`duckdb` local / `bigquery` live) | `models/sources.yml`, `models/marts/mart_retail_net_revenue_monthly.sql`, `macros/sql_dialect.sql`, `agents/guoglestore_retail_analyst.md` |
| `okf_bundle/` | Curated OKF v0.3 knowledge bundle (10 concept docs + 5 nav = 15 files) | `index.md`, `log.md`, `metrics/`, `policies/`, `tables/` |
| `phase2_agent/` | Read-only Finance LoB LangChain/LangGraph agent (`v0`–`v3`) | `agent.py`, `tools_bq.py` (lexical SQL validator + 500MB cap), `tools_gcs.py` (120s TTL manifest + 256KB bounded read) |
| `phase3_enterprise/` | A2A `v0.3.0+v1.0` ASGI server, Ops agent, Spanner Graph/FGAC, CQRS HITL, deploy scripts | `a2a_server.py`, `ops_agent.py`, `action_subgraph.py`, `spanner_live.py`, `local_graph_engine.py`, `spanner_graph_schema.sql`, `spanner_fgac.sql`, `spanner_blast_radius.gql`, `deploy_cloud_run.sh`, `Dockerfile`, `deploy_agent_engine_a2a.py`, `register_gemini_enterprise.py`, `*_agent_card.json` |
| `eval/` | Deterministic & live Vertex AI evaluation suites + recorded results | `run_eval.py`, `run_lob_eval.py`, `run_rag_vs_okf.py`, `*.yaml`, `results/` |
| `infra/terraform/` | Multi-env (`dev`/`prod`) hybrid GCP + on-prem ERP Terraform blueprint | `main.tf`, `variables.tf`, `outputs.tf`, `environments/{dev,prod}.tfvars`, `README.md` |
| `tests/` | 63 zero-billing unit, parity, eval, and red-team security tests | `test_dbt_parity.py` (1), `test_phase1_invariants.py` (8), `test_phase2_eval.py` (12), `test_phase3_local.py` (17), `test_lob_eval.py` (9), `test_rag_vs_okf.py` (5), `test_security_redteam.py` (11) |

---

## 5. Verified Baselines (Current `main`)

- **Local CI (`.github/workflows/ci.yml`)**: `dbt build --target duckdb` `86` nodes (`1` mart + `85` tests, `±0 KRW` parity, `159` mart rows), `validate_okf.py` `10` concept docs (3 tiers), `pytest tests/` `63 passed`.
- **Exp 1 / 2 / 2B (`eval/results/eval_summary.md`, `gemini-4-hydrogen` `thinking_level="medium"`)**: `v3` Dev `100% (5/5)` (`1.0` SQL, `-69%` bytes processed), Holdout `pass@1 100.0%` / `pass^3 100.0%` vs `v0 66.7%`, Exp 2 `combined` `100% (8/8)` vs `before_raw 75.0%` (`-63%` proc), Exp 2B Natural `100% (5/5)` (`-64%` proc, `-49%` latency); 72 unique runs / `412` LLM calls / `USD 6.71`.
- **Exp 3 (`eval/results/lob_eval_summary.md`)**: Exp 3A Router (`gemini-4-hydrogen`) `12/12` incl. `3/3` OOS (`6.38s`, `USD 0.061`); Exp 3B Ops (`gemini-4-neon`) `6/6` (`39.70s`, `USD 0.383`, `0.0%` unauthorized writes); combined 18Q `USD 0.444`.
- **Exp 4 (`eval/results/rag_vs_okf_summary.md`, `gemini-4-hydrogen` `thinking_level="medium"`)**: 6-arm controlled ablation (`n=4, k=1`, 36 chunks, `USD 0.474`): Naive RAG `33.3%` contam (`4/12`) / `25.0%` pass vs Filtered `0.0%/0.0%` vs +Notices `0.0%/25.0%` vs +DocDedup `0.0%/25.0%` vs Iso-Token Top-10 `0.0%/100.0%` (`11.3k` in, `USD 0.083`) vs OKF v0.3 Whole-Doc `0.0%/100.0%` (`14.2k` in, `USD 0.097`).

---

## 6. Non-Negotiable Rules

1. **No Hardcoded Cloud IDs or Secrets**: Always use `<PROJECT_ID>`, `<BUCKET>`, `<CLOUD_RUN_URL>` placeholders in tracked files; read live values from env vars or Secret Manager.
2. **Accounting Invariants**: KST (`Asia/Seoul`), VAT-inclusive INT64 `*_krw` (`cost_krw` VAT-exclusive), 3-CTE `UNION ALL` (`ordered_at` GMV, `raw_order_items.confirmed_at` recognized supply & `distinct_customers`, `completed_date` completed refunds), `NUMERIC '1.1'` + `ROUND_HALF_AWAY_FROM_ZERO`, non-additive `distinct_customers`.
3. **Vertex AI Gemini 4 Endpoint**: Always use `VERTEX_LOCATION=global` for `gemini-4-hydrogen`, `gemini-4-neon`, `gemini-4-carbon` (and optional Long-Term GA / ultra-low-cost tiers `gemini-3.8-flash` / `gemini-3.5-flash-lite`; omit `temperature=0` since Gemini 3.8/4 ignore custom sampling params and configure `thinking_level`).
4. **CQRS & SoD Isolation**: Keep Read Plane (`phase2_agent/tools_bq.py`, Finance SA) isolated from Write Plane (`phase3_enterprise/action_subgraph.py`, `ops_agent.py`, `ops-executor` SA). Never import BigQuery clients in `action_subgraph.py`; never expose `/actions/{id}/decision` or `/reconcile` on `finance` or `ops` profiles.
5. **Fail Closed in Live Mode**: When `GUOGLESTORE_LIVE_MODE=1`, do not fall back to local CSVs, local OKF bundles (`OKF_ALLOW_LOCAL_FALLBACK=0`), stub ERP executors, or unverified approvers/requesters.
6. **Version Control Safety**: Never run `git push` without explicit user confirmation.
