# GuogleStore Retail Data & Enterprise Agent Reference (`gougle-store`)

Reference implementation for the 6-part **GuogleStore Korean Retail AI Agent Architecture** series — built on a **Shared Data & Context Foundation (Posts 1–2) + LoB-Specialized Agents (Posts 3–5: Finance/Revenue Analytics LoB; Post 6: Merchandising/QA & VIP CS Operations LoB) + Unified Enterprise Front Door (Gemini Enterprise + A2A)**:

1. **Phase 1 (`phase1_data/`, `okf_bundle/`)** — Posts 1 & 2 (Shared Data & Context Foundation): Deterministic Korean Retail dataset (`guoglestore_raw` 7 tables + `guoglestore_mart` 1 table, `SEED = 20260815`), `dbt-labs/agents_schema` BigQuery `AGENTS` catalog (5 tables, 64 columns), and OKF v0.3 unstructured knowledge bundle (8 concept docs + 5 navigation files) with static `okf_manifest.json` indexing.
2. **Phase 2 (`phase2_agent/`, `eval/`)** — Posts 3 & 4 (Finance / Revenue Analytics LoB Agent): LangChain `1.7.1` + LangGraph `1.3.5` + Vertex AI `gemini-3.8-flash` (`location="global"`) Read-Only agent (`v0`–`v3`), 500MB BigQuery `dry_run` + `maximum_bytes_billed` guardrails, `okf_manifest.json` cold-start caching, Pydantic `AgentResponse` sidecar, `AuditCallbackHandler`, and 2-tier deterministic evaluation harness (Dev 5 + frozen Holdout 3, 70-record live results in `eval/results/eval_summary.md`).
3. **Phase 3a (`phase3_enterprise/` deployment & A2A)** — Post 5 (Agent Runtime, Cloud Run & Gemini Enterprise Front Door): Dual A2A `v0.3.0 + v1.0` (`a2a-sdk==1.4.1`) ASGI server (`a2a_server.py`, `Dockerfile`, `deploy_cloud_run.sh`), Vertex AI Agent Engine `A2aAgent` deployer (`deploy_agent_engine_a2a.py`, no ADK required), ADK `BaseAgent`/`AdkApp` wrapper reference (`adk_wrapper_reference.py` for `adkAgentDefinition`), and Gemini Enterprise Discovery Engine registrar (`register_gemini_enterprise.py`, `gemini_enterprise_agent_card.json`).
4. **Phase 3b (`phase3_enterprise/` graph & HITL)** — Post 6 (Merchandising/QA & VIP CS Operations LoB Agent): Cloud Spanner Graph DDL (`CREATE PROPERTY GRAPH` + `SharedComponents` `COMP-BATT-L9`) & bidirectional ISO GQL Blast Radius query, zero-billing local `networkx==3.7` verification engine, and CQRS Write Plane + LangGraph `interrupt()` HITL `action_subgraph.py` with non-LLM deterministic executor.

## Quickstart (Local Zero-Billing Verification — All 3 Phases)

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e .

# Phase 1: Generate deterministic CSVs, 5 raw docs, and expected ground truth
.venv/bin/python phase1_data/generate_data.py --out-dir generated

# Phase 1: Validate OKF v0.3 bundle and emit static okf_manifest.json
.venv/bin/python phase1_data/validate_okf.py okf_bundle \
  --require-all-tiers \
  --manifest-out generated/okf_manifest.json

# Phase 1: Export BigQuery AGENTS schema JSONL locally (zero billing)
.venv/bin/python phase1_data/sync_agents_schema.py --dry-run-dir generated/agents_jsonl

# Run ALL 22 local zero-billing unit tests across Phase 1, Phase 2, and Phase 3
.venv/bin/pytest tests/ -v
```

## Google Cloud Deployment & Live Verification

Set environment variables (or copy `.env.example` to `.env`):

```bash
export GOOGLE_CLOUD_PROJECT=<PROJECT_ID>
export GUOGLESTORE_BUCKET=<BUCKET>

# Phase 1: Deploy BigQuery (raw, mart, AGENTS) + GCS (docs, okf_bundle, okf_manifest.json) + smoke tests
.venv/bin/python phase1_data/deploy_gcp.py

# Phase 2: Run live Vertex AI (gemini-3.8-flash, location="global") evaluation suite
.venv/bin/python eval/run_eval.py --help

# Phase 3: Start local A2A v0.3.0+v1.0 ASGI server (see phase3_enterprise/README.md for Cloud Run, Agent Engine & Gemini Enterprise)
.venv/bin/uvicorn phase3_enterprise.a2a_server:create_a2a_asgi_app --factory --host 127.0.0.1 --port 8080
```
