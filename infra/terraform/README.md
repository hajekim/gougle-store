# GuogleStore Hybrid Production Terraform Blueprint (`infra/terraform`)

This Terraform module separates **zero-billing local/CI verification** (`.github/workflows/ci.yml`) from **always-on hybrid production infrastructure** (`environments/prod.tfvars`).

## What Is Provisioned
- **Least-Privilege LoB IAM**: Dataset-scoped BigQuery `dataViewer` (`guoglestore_raw`, `guoglestore_mart`, `AGENTS` — never project-wide) for `guoglestore-finance-sa`, and bucket-scoped GCS `objectViewer` for both Finance and Ops SAs.
- **Hybrid On-Prem + Cloud Connectivity**: Cloud Run v2 `Direct VPC Egress` (`PRIVATE_RANGES_ONLY`) + `Secret Manager` (`ONPREM_ERP_BEARER_TOKEN`) so `HttpErpActionExecutor` reaches private on-prem ERP/PG APIs over Cloud Interconnect / HA VPN or Private Service Connect.
- **Production Stateful Services (`prod.tfvars`)**: Cloud Spanner Enterprise (`guoglestore-graph / guoglestore`), Cloud SQL PostgreSQL 16 (regional HA for durable LangGraph `PostgresSaver` / A2A `TaskStore`), and warm Cloud Run instances (`min_instances = 1`).
- **Dev Cost-Control Profile (`dev.tfvars`)**: `min_instances = 0`, `enable_spanner = false`, `enable_cloud_sql = false`.

## Usage
```bash
cd infra/terraform
terraform init
terraform plan \
  -var-file="environments/prod.tfvars" \
  -var="project_id=<PROJECT_ID>" \
  -var="okf_bucket_name=<BUCKET>" \
  -var="container_image=us-central1-docker.pkg.dev/<PROJECT_ID>/guoglestore-apps/guoglestore-ops-a2a:<GIT_SHA>"
```
