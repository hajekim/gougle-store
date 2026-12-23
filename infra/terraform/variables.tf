variable "project_id" {
  type        = string
  description = "Google Cloud project ID."
}

variable "region" {
  type        = string
  default     = "us-central1"
  description = "Primary Google Cloud region."
}

variable "environment" {
  type        = string
  default     = "prod"
  description = "Deployment environment (dev or prod)."
}

variable "live_mode" {
  type        = bool
  default     = true
  description = "Enable GUOGLESTORE_LIVE_MODE=1 on Cloud Run services (true in prod; false in zero-billing dev without Spanner)."
}

variable "okf_bucket_name" {
  type        = string
  description = "Cloud Storage bucket hosting the OKF v0.3 bundle and okf_manifest.json."
}

variable "container_image" {
  type        = string
  description = "Immutable Artifact Registry container image URI (pinned by Git SHA or digest)."
}

variable "min_instances" {
  type        = number
  default     = 1
  description = "Minimum warm Cloud Run instances (1+ in prod to eliminate cold starts; 0 in dev)."
}

variable "max_instances" {
  type        = number
  default     = 20
  description = "Maximum Cloud Run instances."
}

variable "enable_spanner" {
  type        = bool
  default     = true
  description = "Provision Cloud Spanner Enterprise for live Supply Chain Graph and CQRS ActionProposals."
}

variable "spanner_processing_units" {
  type        = number
  default     = 100
  description = "Spanner Enterprise processing units (100 PU minimum; scale to 1000+ PU for high-QPS prod)."
}

variable "enable_cloud_sql" {
  type        = bool
  default     = false
  description = "Provision Cloud SQL PostgreSQL 16 for stateful LangGraph PostgresSaver interrupt workers (off by default: ops_executor persists ActionProposals directly in Spanner OLTP)."
}

variable "cloud_sql_tier" {
  type        = string
  default     = "db-custom-2-7680"
  description = "Cloud SQL machine tier."
}

variable "vpc_network_id" {
  type        = string
  default     = ""
  description = "VPC network self-link for Direct VPC Egress to on-prem ERP (Cloud Interconnect / HA VPN) and Cloud SQL."
}

variable "vpc_subnet_name" {
  type        = string
  default     = ""
  description = "VPC subnetwork name for Cloud Run Direct VPC Egress."
}

variable "onprem_erp_base_url" {
  type        = string
  default     = "https://erp.internal.example.com"
  description = "Private on-prem or cloud ERP base URL reached via Direct VPC Egress / PSC."

  validation {
    condition     = startswith(var.onprem_erp_base_url, "https://")
    error_message = "onprem_erp_base_url must start with https://."
  }
}

variable "enable_onprem_erp_secret" {
  type        = bool
  default     = false
  description = "Mount ONPREM_ERP_BEARER_TOKEN on ops_executor once a secret version has been populated (also gates ops_executor creation unless allow_unauthenticated_erp_calls = true)."
}

variable "allow_unauthenticated_erp_calls" {
  type        = bool
  default     = false
  description = "Set true only when mTLS or Private Service Connect authenticates ERP calls without ONPREM_ERP_BEARER_TOKEN."
}

variable "enable_hitl_jwt_pubkey_secret" {
  type        = bool
  default     = false
  description = "Mount HITL_APPROVER_JWT_PUBLIC_KEY_PEM (single RS256 IdP public key) on ops_executor once populated."
}

variable "enable_hitl_jwt_public_keys_secret" {
  type        = bool
  default     = false
  description = "Mount HITL_APPROVER_JWT_PUBLIC_KEYS_JSON (multi-kid RS256 JSON keyset) on ops_executor (and ops_a2a when enable_ops_requester_jwt_auth is true) for zero-downtime key rotation."
}

variable "hitl_approver_jwt_jwks_uri" {
  type        = string
  default     = ""
  description = "Optional https:// RS256 JWKS URI (HITL_APPROVER_JWT_JWKS_URI) for automatic IdP key rotation."
}

variable "hitl_approver_require_email" {
  type        = bool
  default     = false
  description = "Require verified email claim on ops_executor RS256 approver JWTs (automatically enabled whenever cloud_iap_audience is non-empty for cross-provider IAP-vs-IdP Maker-Checker SoD)."
}

variable "enable_ops_requester_jwt_auth" {
  type        = bool
  default     = false
  description = "Mount HITL_APPROVER_JWT_PUBLIC_KEY_PEM on ops_a2a to verify end-user X-End-User-Authorization JWTs. Keep false unless ops_a2a is placed behind Cloud IAP (cloud_iap_audience) or an auth proxy forwarding end-user JWTs; otherwise direct Discovery Engine OIDC calls will fail closed with HTTP 401."
}

variable "enable_cloud_sql_uri_secret" {
  type        = bool
  default     = false
  description = "Mount HITL_CHECKPOINT_POSTGRES_URI on ops_executor once Cloud SQL secret version is populated."
}

variable "cloud_run_ingress" {
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"
  description = "Cloud Run ingress policy for finance_a2a and ops_a2a (INGRESS_TRAFFIC_ALL with IAM auth for Discovery Engine, or INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER behind internal LB/PSC)."
}

variable "ops_executor_ingress" {
  type        = string
  default     = "INGRESS_TRAFFIC_INTERNAL_ONLY"
  description = "Cloud Run ingress policy for ops_executor (defaults to internal-only; never exposed to Discovery Engine or public traffic)."
}

variable "cloud_sql_proxy_image" {
  type        = string
  default     = "gcr.io/cloud-sql-connectors/cloud-sql-proxy:2.28.2"
  description = "Pinned Cloud SQL Auth Proxy v2 sidecar image used for --auto-iam-authn PostgreSQL connectivity (override with the latest v2 patch tag when deploying)."
}

variable "hitl_jwt_issuer" {
  type        = string
  default     = ""
  description = "Optional IdP JWT issuer override (HITL_APPROVER_JWT_ISSUER) for RS256 approver & caller verification."
}

variable "hitl_jwt_audience" {
  type        = string
  default     = ""
  description = "Optional IdP JWT audience override (HITL_APPROVER_JWT_AUDIENCE) for ops_executor RS256 approver verification."
}

variable "ops_hitl_jwt_audience" {
  type        = string
  default     = ""
  description = "Optional distinct IdP JWT audience for ops_a2a caller identity verification (falls back to hitl_jwt_audience when empty)."
}

variable "cloud_iap_audience" {
  type        = string
  default     = ""
  description = "Cloud IAP audience (/projects/<NUMBER>/global/backendServices/<ID>) for cryptographic X-Goog-IAP-JWT-Assertion ES256 verification on ops_a2a."
}

variable "finance_a2a_public_url" {
  type        = string
  default     = ""
  description = "Explicit HTTPS A2A_PUBLIC_URL advertised in finance_a2a Agent Card after first apply."
}

variable "ops_a2a_public_url" {
  type        = string
  default     = ""
  description = "Explicit HTTPS A2A_PUBLIC_URL advertised in ops_a2a Agent Card after first apply."
}

check "vpc_network_and_subnet_paired" {
  assert {
    condition     = (var.vpc_network_id == "") == (var.vpc_subnet_name == "")
    error_message = "vpc_network_id and vpc_subnet_name must either both be set (private Cloud SQL + Direct VPC Egress) or both be empty."
  }
}

check "prod_requires_spanner" {
  assert {
    condition     = var.environment != "prod" || (var.enable_spanner && var.live_mode)
    error_message = "Production environment requires both enable_spanner = true and live_mode = true."
  }
}
