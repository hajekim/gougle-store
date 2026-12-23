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
  default     = true
  description = "Provision Cloud SQL PostgreSQL for durable LangGraph checkpointer and A2A TaskStore."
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
}

variable "enable_onprem_erp_secret" {
  type        = bool
  default     = false
  description = "Mount ONPREM_ERP_BEARER_TOKEN from Secret Manager once a secret version has been populated."
}

variable "cloud_run_ingress" {
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"
  description = "Cloud Run ingress policy (INGRESS_TRAFFIC_ALL with IAM auth for Discovery Engine, or INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER behind internal LB/PSC)."
}
