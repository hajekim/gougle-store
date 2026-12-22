# AGENTS.md — Repository Guide for Coding Agents

## Repository Layout
- `phase1_data/generate_data.py`: Deterministic (`SEED = 20260815`) generator for GuogleStore Korean Retail CSVs (Jan–Sep 2026, `Asia/Seoul`), 5 raw Markdown policy/incident docs, and `expected_ground_truth.json`.
- `phase1_data/sync_agents_schema.py`: Populates BigQuery `AGENTS` dataset (`ROOT`, `SKILL_USE`, `DBT_MODEL`, `DBT_COLUMN`, `DBT_DEPENDENCY`) or writes local JSONL via `--dry-run-dir`.
- `phase1_data/validate_okf.py`: Validates an OKF v0.3 directory (`okf_version: "0.3"`, lifecycle fields, 3-tier trust via `verified.at >= generated.at`, footnote cross-checks, newest-first `log.md`) and writes `okf_manifest.json` via `--manifest-out`.
- `phase1_data/deploy_gcp.py`: End-to-end Google Cloud deployer and live smoke test runner (BigQuery + Cloud Storage). Requires `GOOGLE_CLOUD_PROJECT` and `GUOGLESTORE_BUCKET` via environment variables or CLI flags.
- `okf_bundle/`: 13-file OKF v0.3 curated knowledge bundle (`index.md`, `log.md`, `metrics/`, `tables/`, `policies/`).
- `tests/test_phase1_invariants.py`: Zero-billing unit tests covering VAT Act Art. 29(5) formulas, header-to-item proration, channel invariants, 3-level supplier Blast Radius, OKF validation, and `AGENTS` dry-run JSONL.

## Environment & Commands
- Python environment: `.venv/bin/python` (managed via `uv`).
- Local zero-billing checks:
  - `.venv/bin/pytest tests/test_phase1_invariants.py -v`
  - `.venv/bin/python phase1_data/validate_okf.py okf_bundle --require-all-tiers --manifest-out generated/okf_manifest.json`
  - `.venv/bin/python phase1_data/sync_agents_schema.py --dry-run-dir generated/agents_jsonl`
- Live Google Cloud deployment (requires authenticated `gcloud` / ADC):
  - `GOOGLE_CLOUD_PROJECT=<PROJECT_ID> GUOGLESTORE_BUCKET=<BUCKET> .venv/bin/python phase1_data/deploy_gcp.py`

## Non-Negotiable Repository Rules
1. Never hardcode personal GCP project IDs or bucket names in tracked files; use `<PROJECT_ID>` / `<BUCKET>` placeholders and read live values from env vars or CLI flags.
2. Preserve all accounting invariants (KST `Asia/Seoul`, VAT-inclusive INT64 `*_krw`, `ROUND((item_gross_krw - item_company_coupon_krw) / 1.1)` minus `ROUND(refund_amount_krw / 1.1)` via `UNION ALL` by `completed_date` month, Non-additive `distinct_customers`).
3. Never run `git push` without explicit user instruction.
