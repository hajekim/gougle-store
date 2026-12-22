# AGENTS.md — Repository Guide for Coding Agents

## Repository Layout

### Phase 1 — Structured Data (`BigQuery AGENTS`) & Unstructured Knowledge (`OKF v0.3`)
- `phase1_data/generate_data.py`: Deterministic (`SEED = 20260815`) generator for GuogleStore Korean Retail CSVs (Jan–Sep 2026, `Asia/Seoul`), 5 raw Markdown policy/incident docs, and `expected_ground_truth.json`.
- `phase1_data/sync_agents_schema.py`: Populates BigQuery `AGENTS` dataset (`ROOT`, `SKILL_USE`, `DBT_MODEL`, `DBT_COLUMN`, `DBT_DEPENDENCY`) or writes local JSONL via `--dry-run-dir`. Pass Python `dict` directly for native BigQuery `JSON` `meta` fields (never `json.dumps`).
- `phase1_data/validate_okf.py`: Validates an OKF v0.3 directory (`okf_version: "0.3"`, lifecycle fields, 3-tier trust via `verified.at >= generated.at`, footnote cross-checks, newest-first `log.md`) and writes `okf_manifest.json` via `--manifest-out`. Default mode is production-safe; pass `--require-all-tiers` for demo/eval checks.
- `phase1_data/deploy_gcp.py`: End-to-end Google Cloud deployer and live smoke test runner (BigQuery + Cloud Storage). Reads `GOOGLE_CLOUD_PROJECT` and `GUOGLESTORE_BUCKET` from env vars or CLI flags.
- `okf_bundle/`: 15-file OKF v0.3 curated knowledge bundle (**10 concept docs + 5 navigation files** = 15 files; `index.md`, `log.md`, `metrics/`, `tables/`, `policies/`), carrying `lob_scope` metadata including 2 Ops policies (`policies/supply-recall-settlement-hold.md` and `policies/vip-compensation-coupon.md`).

### Phase 2 — LangChain + LangGraph Agent (`v0`–`v3`) & Deterministic Eval Harness
- `phase2_agent/tools_bq.py`: Read-only BigQuery toolkit (`validate_readonly_sql` blocking 17 DML/DDL keywords, 500MB `dry_run` + `maximum_bytes_billed`, 30s timeout, 100-row cap, `executed_sqls` audit trail, plus `AGENTS` tools for `v1`+).
- `phase2_agent/tools_gcs.py`: Cloud Storage / OKF v0.3 toolkit with cold-start `okf_manifest.json` caching (eliminating N+1 GCS reads) and deterministic code-computed `trust_tier` / `is_stale`.
- `phase2_agent/agent.py`: LangChain `1.7.1` + LangGraph `1.3.5` agent builder (`v0`–`v3`) using Vertex AI `gemini-3.8-flash` (`vertexai=True, location="global"`), typed `AgentResponse` (`StructuredRow`/`StructuredCell` to prevent Gemini OpenAPI dict stripping), and `AuditCallbackHandler`.
- `eval/dev_queries.yaml` & `eval/holdout_queries.yaml`: Physically isolated Dev(5) and frozen Holdout(3) evaluation suites.
- `eval/run_eval.py` & `eval/results/eval_summary.md`: 2-tier deterministic evaluation runner (Tier 1 SQL match `±1 KRW`, Tier 2 `AgentResponse` sidecar hallucination check, governance/over-refusal checks, anti-Goodharting trajectory metrics) and live 70-run scorecard.
- `eval/run_rag_vs_okf.py`, `eval/results/exp4_rag_vs_okf.json`, & `eval/results/rag_vs_okf_summary.md`: Exp 4 Naive Vector RAG vs OKF v0.3 Governed Context A/B comparison (`--mode local|live`; live results: Naive RAG **33.3%** Top-3 contamination / **50.0%** governance pass vs OKF v0.3 **0.0%** contamination / **100.0%** pass, `USD 0.053`).

### Phase 3 — Runtime Deployment, Gemini Enterprise A2A (Post 5) & Spanner Graph / CQRS HITL (Post 6)
- `phase3_enterprise/a2a_server.py`, `Dockerfile`, `deploy_cloud_run.sh`: Dual A2A `v0.3.0 + v1.0` (`a2a-sdk==1.4.1`) ASGI server (`create_a2a_asgi_app` factory, `GUOGLESTORE_LIVE_MODE=1`, `LOB_PROFILE=finance|ops|all`, `/healthz`, `A2A_PUBLIC_URL`) and Cloud Run `--no-allow-unauthenticated` deployment script supporting dual LoB Cloud Run services with dedicated custom Service Accounts via `--service-account` (`guoglestore-finance-a2a` / `guoglestore-finance-sa` with `LOB_PROFILE=finance` and `guoglestore-ops-a2a` / `guoglestore-ops-sa` with `LOB_PROFILE=ops`, plus combined `all` demo mode).
- `phase3_enterprise/ops_agent.py`: Shared MD/QA & VIP CS Ops LoB agent (`OpsAgentResponse`, `run_ops_agent`, default model `gemini-4-neon`) integrating live `SpannerGraphEngine` / local `LocalSupplyGraphEngine`, `lob_scope`-filtered OKF v0.3 policies, and CQRS HITL proposal tools; used by `a2a_server.py` (`LOB_PROFILE=ops|all`), `deploy_agent_engine_a2a.py --lob-profile ops`, and `eval/run_lob_eval.py`.
- `phase3_enterprise/deploy_agent_engine_a2a.py` & `phase3_enterprise/adk_wrapper_reference.py`: Dual-LoB Vertex AI Agent Engine `A2aAgent` deployer (`--lob-profile finance|ops`, no ADK required; `google-cloud-aiplatform==2.13.0` requires `a2a-sdk[http-server]>=0.3.20,<1.0.0` and `google-genai<3.0.0`) plus thin Google ADK `BaseAgent`/`AdkApp` reference wrapper for native `adkAgentDefinition`.
- `phase3_enterprise/register_gemini_enterprise.py`, `phase3_enterprise/gemini_enterprise_agent_card.json`, `phase3_enterprise/finance_agent_card.json`, & `phase3_enterprise/ops_agent_card.json`: Discovery Engine `v1alpha` registrar (`a2aAgentDefinition`, `protocolVersion: "0.3.0"`, `--lob-profile finance|ops|all` registering `GuogleStore Finance Agent` & `GuogleStore Ops Agent`), demo OAuth 2.0 3LO template, and production separate LoB Agent Cards (Finance `bigquery.readonly` vs Ops `spanner.data`, each with explicit Non-goals).
- `phase3_enterprise/spanner_graph_schema.sql`, `phase3_enterprise/spanner_blast_radius.gql`, `phase3_enterprise/deploy_spanner_graph.py`, & `phase3_enterprise/spanner_live.py`: Live **Cloud Spanner Enterprise** (`guoglestore-graph / guoglestore`) `CREATE PROPERTY GRAPH` DDL (`SharedComponents` `COMP-BATT-L9`, `ActionProposals` with `UNIQUE(idempotency_key)`), bidirectional variable-length ISO GQL Blast Radius query, idempotent CSV loader & live GQL verifier (`deploy_spanner_graph.py` — 0 DDL/GQL errors, 100% match with NetworkX), and live Spanner adapters (`SpannerGraphEngine`, `SpannerActionProposalStore`).
- `phase3_enterprise/local_graph_engine.py`: Zero-billing `networkx==3.7` `MultiDiGraph` engine replicating the exact Blast Radius traversal locally (Cloud Spanner Emulator does not support Spanner Graph).
- `phase3_enterprise/action_subgraph.py`: CQRS Write Plane (`propose_settlement_hold`, `propose_vip_coupon` -> `PENDING_APPROVAL` only) + LangGraph `interrupt()` HITL approval gate + non-LLM deterministic executor (`APPROVED_EXECUTED` / `REJECTED`), backed by live Spanner OLTP `ActionProposals` (`SpannerActionProposalStore`) with a thread-safe local SQLite fallback (`ActionProposalStore`), enforcing Approver RBAC (`APPROVER_ROLES_BY_ACTION`), policy caps (`50,000,000 KRW` hold / `50,000 KRW` VIP coupon), and `policy_ref` / `trace_id` audit fields. Never import BigQuery clients here.
- `eval/routing_queries.yaml` (10), `eval/lob_ops_queries.yaml` (6), `eval/run_lob_eval.py` (`--mode local|live`), `eval/results/exp3_lob_routing_ops.json`, & `eval/results/lob_eval_summary.md`: Exp 3 Cross-LoB Router & Ops LoB evaluation suite (live 3-tier Gemini results: `gemini-4-hydrogen` Exp 3A **10/10** `4.03s` `USD 0.026`, `gemini-4-neon` Exp 3B **6/6** `27.28s` `USD 0.097` / **0.0% Unauthorized Write**, combined `USD 0.12`).

### Tests (41 Zero-Billing Unit Tests)
- `tests/test_phase1_invariants.py` (7 tests): VAT Art. 29(5), header-item proration, channel invariants, 3-level supplier + `COMP-BATT-L9` Blast Radius, OKF v0.3 spec validation (10 concept docs + 5 nav = 15 files, `lob_scope`), `AGENTS` dry-run JSONL.
- `tests/test_phase2_eval.py` (7 tests): Read-only SQL & 500MB dry-run guardrails, `okf_manifest.json` caching, `AuditCallbackHandler` exception retention, `AgentResponse` serialization, 2-tier grader, env fail-fast.
- `tests/test_phase3_local.py` (14 tests): Local `networkx` Blast Radius vs Ground Truth, CQRS Write Plane isolation, LangGraph `interrupt()` + `Command(resume=...)` HITL lifecycle & idempotency, multithreaded SQLite lock concurrency, policy caps (`50,000,000 KRW` / `50,000 KRW`), Approver RBAC (`APPROVER_ROLES_BY_ACTION`), `policy_ref` / `trace_id`, separate LoB Agent Cards (`finance_agent_card.json`, `ops_agent_card.json`) & Non-goals, `LOB_PROFILE=finance|ops|all` A2A isolation & dual-LoB Gemini Enterprise payload registration, A2A `v0.3.0 + v1.0` ASGI endpoints & `A2A_PUBLIC_URL`, `deploy_spanner_graph.py` row builder, and `spanner_live.py` adapters + Ops model resolution.
- `tests/test_lob_eval.py` (8 tests): Exp 3A routing (10) & Exp 3B Ops (6) YAML schemas, `lob_scope` OKF filtering, Ops toolkit cap & pending-only write guards, local eval invariants (0 unauthorized writes), exact-set precision/recall & confusion matrix, and live result artifact validation.
- `tests/test_rag_vs_okf.py` (5 tests): OKF 10-doc corpus loading without frontmatter, bounded paragraph chunking, OKF lifecycle/LoB filtering (`deprecated`/`draft`/wrong-LoB exclusion + lifecycle notices), local-mode Naive RAG contamination detection vs 0.0% OKF contamination, and governance rubric & payload sanitization.

## Environment & Commands
- Python environment: `.venv/bin/python` (managed via `uv`).
- Full zero-billing verification suite:
  - `.venv/bin/pytest tests/ -v`
  - `.venv/bin/python phase1_data/validate_okf.py okf_bundle --require-all-tiers --manifest-out generated/okf_manifest.json`
  - `.venv/bin/python phase1_data/sync_agents_schema.py --dry-run-dir generated/agents_jsonl`
- Live Google Cloud deployment (requires authenticated `gcloud` / ADC):
  - `GOOGLE_CLOUD_PROJECT=<PROJECT_ID> GUOGLESTORE_BUCKET=<BUCKET> .venv/bin/python phase1_data/deploy_gcp.py`

## Non-Negotiable Repository Rules
1. Never hardcode personal GCP project IDs or bucket names in tracked files; use `<PROJECT_ID>` / `<BUCKET>` / `<CLOUD_RUN_URL>` placeholders and read live values from env vars or CLI flags.
2. Preserve all accounting invariants (KST `Asia/Seoul`, VAT-inclusive INT64 `*_krw`, `ROUND((item_gross_krw - item_company_coupon_krw) / 1.1)` minus `ROUND(refund_amount_krw / 1.1)` via `UNION ALL` by `completed_date` month, Non-additive `distinct_customers`).
3. Always use `location="global"` for Vertex AI Gemini 3/4 models (`gemini-3.8-flash`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-carbon`).
4. Keep Read Plane (BigQuery Read-Only) strictly isolated from Write Plane (`phase3_enterprise/action_subgraph.py`).
5. Never run `git push` without explicit user instruction.
