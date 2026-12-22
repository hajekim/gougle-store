# GuogleStore Retail Data & Enterprise Agent Reference (`gougle-store`)

Reference implementation for the 5-part **GuogleStore Korean Retail AI Agent Architecture** series:

1. **Phase 1 (`phase1_data/`, `okf_bundle/`)** — Posts 1 & 2: Deterministic Korean Retail dataset (`guoglestore_raw` 7 tables + `guoglestore_mart` 1 table, `SEED = 20260815`), `dbt-labs/agents_schema` BigQuery `AGENTS` catalog (5 tables), and OKF v0.3 unstructured knowledge bundle (13 files) with static `okf_manifest.json` indexing.
2. **Phase 2 (`phase2_agent/`, `eval/`)** — Posts 3 & 4: LangChain `1.7.1` + LangGraph `1.3.5` + Vertex AI `gemini-3.8-flash` (`location="global"`) Read-Only agent (`v0`–`v3`), 500MB BigQuery `dry_run` + `maximum_bytes_billed` guardrails, `okf_manifest.json` cold-start caching, Pydantic `AgentResponse` sidecar, `AuditCallbackHandler`, and 2-tier deterministic evaluation harness (Dev 5 + frozen Holdout 3, 70-run live results in `eval/results/eval_summary.md`).
3. **Phase 3 (`phase3_enterprise/`)** — Post 5: Cloud Spanner Graph DDL (`CREATE PROPERTY GRAPH`) & bidirectional ISO GQL Blast Radius query, zero-billing local `networkx==3.7` verification engine (working around Spanner Emulator's lack of Graph support), CQRS Write Plane + LangGraph `interrupt()` HITL `action_subgraph.py` with non-LLM deterministic executor, and A2A v1.0 (`a2a-sdk==1.4.1`) ASGI server with Gemini Enterprise OAuth 2.0 3LO Agent Card template.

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

# Run ALL 21 local zero-billing unit tests across Phase 1, Phase 2, and Phase 3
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

# Phase 3: Start local A2A v1.0 ASGI server (see phase3_enterprise/README.md for Cloud Run + Gemini Enterprise)
.venv/bin/uvicorn phase3_enterprise.a2a_server:app --host 127.0.0.1 --port 8080
```
