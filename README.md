# GuogleStore Retail Data & Enterprise Agent Reference (`gougle-agent`)

Reference implementation for the 5-part GuogleStore Korean Retail architecture series:
1. **Phase 1 (`phase1_data/`, `okf_bundle/`)**: Deterministic Korean Retail dataset (`guoglestore_raw` 7 tables + `guoglestore_mart` 1 table), `dbt-labs/agents_schema` BigQuery `AGENTS` catalog (5 tables), and OKF v0.3 unstructured knowledge bundle with static manifest indexing.
2. **Phase 2+ (Upcoming)**: LangChain + LangGraph agent (`gemini-3.8-flash`, `location="global"`), deterministic Eval & Hill-Climbing harness, and Operational Graph (`networkx` / Spanner Graph) + HITL CQRS Action + A2A v1.0 server.

## Quickstart (Local Zero-Billing Verification)

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e .

# 1. Generate deterministic CSVs, raw docs, and expected ground truth
.venv/bin/python phase1_data/generate_data.py --out-dir generated

# 2. Validate OKF v0.3 bundle and emit static okf_manifest.json
.venv/bin/python phase1_data/validate_okf.py okf_bundle \
  --require-all-tiers \
  --manifest-out generated/okf_manifest.json

# 3. Export BigQuery AGENTS schema JSONL locally (zero billing)
.venv/bin/python phase1_data/sync_agents_schema.py --dry-run-dir generated/agents_jsonl

# 4. Run Phase 1 accounting, channel, supply-chain, and OKF invariant tests
.venv/bin/pytest tests/test_phase1_invariants.py -v
```

## Google Cloud Deployment & Live Smoke Tests

Set environment variables (or copy `.env.example` to `.env`):

```bash
export GOOGLE_CLOUD_PROJECT=<PROJECT_ID>
export GUOGLESTORE_BUCKET=<BUCKET>
.venv/bin/python phase1_data/deploy_gcp.py
```

`deploy_gcp.py` loads `guoglestore_raw`, `guoglestore_mart`, and `AGENTS` into BigQuery, uploads `docs/`, `okf_bundle/` (substituting `<PROJECT_ID>` / `<BUCKET>` placeholders), and `okf_manifest.json` to `gs://<BUCKET>/guoglestore-demo/`, and runs live smoke tests including Ground Truth SQL verification against `expected_ground_truth.json`.
