# CLAUDE.md

Read [`AGENTS.md`](./AGENTS.md) first before making any edits or running deployments.

Key quick pointers:
- Choose the user's adoption level first (Level 1 Local Zero-Billing, Level 2 Finance GCP, Level 3 Full Enterprise Ops/HITL) — do not provision paid Level 3 services unless explicitly requested.
- Verify changes locally with zero cloud cost using `.venv/bin/python -m pytest tests/ -v` and `.venv/bin/dbt build --project-dir dbt_project --profiles-dir dbt_project --target duckdb`.
