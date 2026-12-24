terraform {
  required_version = ">= 1.7.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

data "google_project" "current" {
  project_id = var.project_id
}

# 1. Dedicated LoB & CQRS Service Accounts (Least Privilege + Proposer/Executor SoD)
resource "google_service_account" "finance_lob" {
  account_id   = "guoglestore-fin-${var.environment}"
  display_name = "GuogleStore Finance LoB Agent SA (${var.environment})"
  description  = "Dataset-scoped BigQuery Read-Only, bucket-scoped GCS OKF Read-Only, and Vertex AI SA."
}

resource "google_service_account" "ops_lob" {
  account_id   = "guoglestore-ops-${var.environment}"
  display_name = "GuogleStore Ops Proposer Agent SA (${var.environment})"
  description  = "Spanner FGAC guoglestore_ops_proposer (read + column-restricted INSERT only), GCS OKF read, Vertex AI. Zero ERP/JWT credentials."
}

resource "google_service_account" "ops_executor" {
  account_id   = "guoglestore-exec-${var.environment}"
  display_name = "GuogleStore Ops Deterministic Executor SA (${var.environment})"
  description  = "Dedicated HITL Executor SA: Spanner FGAC guoglestore_ops_executor, Cloud SQL checkpointer, ERP & JWT public-key secrets. Zero LLM access."
}

# 2. Dataset-Scoped BigQuery IAM for Finance LoB (Zero Project-Wide dataViewer)
resource "google_bigquery_dataset_iam_member" "finance_raw_viewer" {
  dataset_id = "guoglestore_raw"
  role       = "roles/bigquery.dataViewer"
  member     = "serviceAccount:${google_service_account.finance_lob.email}"
}

resource "google_bigquery_dataset_iam_member" "finance_mart_viewer" {
  dataset_id = "guoglestore_mart"
  role       = "roles/bigquery.dataViewer"
  member     = "serviceAccount:${google_service_account.finance_lob.email}"
}

resource "google_bigquery_dataset_iam_member" "finance_agents_viewer" {
  dataset_id = "AGENTS"
  role       = "roles/bigquery.dataViewer"
  member     = "serviceAccount:${google_service_account.finance_lob.email}"
}

resource "google_project_iam_member" "finance_bq_job_user" {
  project = var.project_id
  role    = "roles/bigquery.jobUser"
  member  = "serviceAccount:${google_service_account.finance_lob.email}"
}

resource "google_project_iam_member" "finance_vertex_user" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_service_account.finance_lob.email}"
}

# 3. Bucket-Scoped GCS OKF Read-Only IAM for Both LoBs
resource "google_storage_bucket_iam_member" "finance_okf_viewer" {
  bucket = var.okf_bucket_name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.finance_lob.email}"
}

resource "google_storage_bucket_iam_member" "ops_okf_viewer" {
  bucket = var.okf_bucket_name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.ops_lob.email}"
}

resource "google_project_iam_member" "ops_vertex_user" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_service_account.ops_lob.email}"
}

# 4. Production Operational Graph & OLTP (Cloud Spanner Enterprise + FGAC Role Separation)
resource "google_spanner_instance" "ops_graph" {
  count            = var.enable_spanner ? 1 : 0
  name             = "guoglestore-graph-${var.environment}"
  config           = "regional-${var.region}"
  display_name     = "GuogleStore Supply Graph (${var.environment})"
  edition          = "ENTERPRISE"
  processing_units = var.spanner_processing_units
}

resource "google_spanner_database" "ops_graph_db" {
  count               = var.enable_spanner ? 1 : 0
  instance            = google_spanner_instance.ops_graph[0].name
  name                = "guoglestore"
  deletion_protection = var.environment == "prod"
}

# Proposer SA (LLM Ops Agent): Spanner FGAC guoglestore_ops_proposer ONLY (zero broad databaseUser)
resource "google_spanner_database_iam_member" "ops_proposer_fgac_access" {
  count    = var.enable_spanner ? 1 : 0
  instance = google_spanner_instance.ops_graph[0].name
  database = google_spanner_database.ops_graph_db[0].name
  role     = "roles/spanner.fineGrainedAccessUser"
  member   = "serviceAccount:${google_service_account.ops_lob.email}"
}

resource "google_spanner_database_iam_member" "ops_proposer_role" {
  count    = var.enable_spanner ? 1 : 0
  instance = google_spanner_instance.ops_graph[0].name
  database = google_spanner_database.ops_graph_db[0].name
  role     = "roles/spanner.databaseRoleUser"
  member   = "serviceAccount:${google_service_account.ops_lob.email}"
  condition {
    title      = "guoglestore_ops_proposer_fgac"
    expression = "resource.type == \"spanner.googleapis.com/DatabaseRole\" && resource.name.endsWith(\"/databaseRoles/guoglestore_ops_proposer\")"
  }
}

# Executor SA (Deterministic HITL Service): Spanner FGAC guoglestore_ops_executor ONLY
resource "google_spanner_database_iam_member" "ops_executor_fgac_access" {
  count    = var.enable_spanner ? 1 : 0
  instance = google_spanner_instance.ops_graph[0].name
  database = google_spanner_database.ops_graph_db[0].name
  role     = "roles/spanner.fineGrainedAccessUser"
  member   = "serviceAccount:${google_service_account.ops_executor.email}"
}

resource "google_spanner_database_iam_member" "ops_executor_role" {
  count    = var.enable_spanner ? 1 : 0
  instance = google_spanner_instance.ops_graph[0].name
  database = google_spanner_database.ops_graph_db[0].name
  role     = "roles/spanner.databaseRoleUser"
  member   = "serviceAccount:${google_service_account.ops_executor.email}"
  condition {
    title      = "guoglestore_ops_executor_fgac"
    expression = "resource.type == \"spanner.googleapis.com/DatabaseRole\" && resource.name.endsWith(\"/databaseRoles/guoglestore_ops_executor\")"
  }
}

# 5. Production Durable Checkpointer (Cloud SQL PostgreSQL 16 with TLS — wired to Ops Executor)
resource "google_sql_database_instance" "agent_state" {
  count               = var.enable_cloud_sql ? 1 : 0
  name                = "guoglestore-agent-state-${var.environment}"
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = var.environment == "prod"

  settings {
    tier              = var.cloud_sql_tier
    availability_type = var.environment == "prod" ? "REGIONAL" : "ZONAL"
    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
      transaction_log_retention_days = 7
    }
    database_flags {
      name  = "cloudsql.iam_authentication"
      value = "on"
    }
    ip_configuration {
      ipv4_enabled    = var.vpc_network_id == ""
      private_network = var.vpc_network_id != "" ? var.vpc_network_id : null
      ssl_mode        = "ENCRYPTED_ONLY"
    }
  }
}

resource "google_sql_database" "agent_state_db" {
  count    = var.enable_cloud_sql ? 1 : 0
  name     = "guoglestore_state"
  instance = google_sql_database_instance.agent_state[0].name
}

resource "google_sql_user" "agent_state_user" {
  count    = var.enable_cloud_sql ? 1 : 0
  name     = trimsuffix(google_service_account.ops_executor.email, ".gserviceaccount.com")
  instance = google_sql_database_instance.agent_state[0].name
  type     = "CLOUD_IAM_SERVICE_ACCOUNT"
}

resource "google_project_iam_member" "ops_executor_cloudsql_client" {
  count   = var.enable_cloud_sql ? 1 : 0
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.ops_executor.email}"
}

resource "google_project_iam_member" "ops_executor_cloudsql_instance_user" {
  count   = var.enable_cloud_sql ? 1 : 0
  project = var.project_id
  role    = "roles/cloudsql.instanceUser"
  member  = "serviceAccount:${google_service_account.ops_executor.email}"
}

# 6. Secret Manager (Scoped Exclusively to Ops Executor SA — Never Mounted in LLM Proposer)
resource "google_secret_manager_secret" "onprem_erp_token" {
  secret_id = "guoglestore-onprem-erp-token-${var.environment}"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "ops_executor_erp_token_accessor" {
  secret_id = google_secret_manager_secret.onprem_erp_token.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.ops_executor.email}"
}

resource "google_secret_manager_secret" "hitl_jwt_public_key" {
  secret_id = "guoglestore-hitl-jwt-pubkey-${var.environment}"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "ops_executor_jwt_pubkey_accessor" {
  secret_id = google_secret_manager_secret.hitl_jwt_public_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.ops_executor.email}"
}

# Non-secret RS256 public key is also readable by ops_a2a ONLY when requester JWT auth is enabled
# so it can cryptographically verify caller Bearer JWTs for proposed_by Maker-Checker attribution.
resource "google_secret_manager_secret_iam_member" "ops_lob_jwt_pubkey_accessor" {
  count     = var.enable_ops_requester_jwt_auth ? 1 : 0
  secret_id = google_secret_manager_secret.hitl_jwt_public_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.ops_lob.email}"
}

resource "google_secret_manager_secret" "hitl_jwt_public_keys" {
  secret_id = "guoglestore-hitl-jwt-pubkeys-${var.environment}"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "ops_executor_jwt_pubkeys_accessor" {
  secret_id = google_secret_manager_secret.hitl_jwt_public_keys.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.ops_executor.email}"
}

resource "google_secret_manager_secret_iam_member" "ops_lob_jwt_pubkeys_accessor" {
  count     = var.enable_ops_requester_jwt_auth ? 1 : 0
  secret_id = google_secret_manager_secret.hitl_jwt_public_keys.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.ops_lob.email}"
}

resource "google_secret_manager_secret" "hitl_checkpoint_pg_uri" {
  count     = var.enable_cloud_sql ? 1 : 0
  secret_id = "guoglestore-hitl-pg-uri-${var.environment}"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "ops_executor_pg_uri_accessor" {
  count     = var.enable_cloud_sql ? 1 : 0
  secret_id = google_secret_manager_secret.hitl_checkpoint_pg_uri[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.ops_executor.email}"
}

# 7. Dual-LoB Cloud Run v2 Services (Direct VPC Egress for On-Prem ERP Hybrid Connectivity)
resource "google_cloud_run_v2_service" "finance_a2a" {
  name                = "guoglestore-finance-a2a-${var.environment}"
  location            = var.region
  ingress             = var.cloud_run_ingress
  deletion_protection = var.environment == "prod"

  template {
    service_account = google_service_account.finance_lob.email
    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }
    containers {
      image = var.container_image
      ports {
        container_port = 8080
      }
      startup_probe {
        http_get {
          path = "/healthz"
        }
        initial_delay_seconds = 5
        period_seconds        = 5
        failure_threshold     = 12
      }
      liveness_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds    = 30
        failure_threshold = 3
      }
      resources {
        limits = {
          cpu    = "2"
          memory = "2Gi"
        }
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GUOGLESTORE_LIVE_MODE"
        value = var.live_mode ? "1" : "0"
      }
      env {
        name  = "LOB_PROFILE"
        value = "finance"
      }
      env {
        name  = "GUOGLESTORE_BUCKET"
        value = var.okf_bucket_name
      }
      env {
        name  = "GEMINI_MODEL_ID"
        value = "gemini-4-hydrogen"
      }
      dynamic "env" {
        for_each = var.finance_a2a_public_url != "" ? [1] : []
        content {
          name  = "A2A_PUBLIC_URL"
          value = var.finance_a2a_public_url
        }
      }
    }
  }
}

resource "google_cloud_run_v2_service" "ops_a2a" {
  name                = "guoglestore-ops-a2a-${var.environment}"
  location            = var.region
  ingress             = var.cloud_run_ingress
  deletion_protection = var.environment == "prod"
  depends_on = [
    google_spanner_database_iam_member.ops_proposer_fgac_access,
    google_spanner_database_iam_member.ops_proposer_role,
    google_secret_manager_secret_iam_member.ops_lob_jwt_pubkey_accessor,
    google_secret_manager_secret_iam_member.ops_lob_jwt_pubkeys_accessor,
  ]

  template {
    service_account = google_service_account.ops_lob.email
    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }
    containers {
      image = var.container_image
      ports {
        container_port = 8080
      }
      startup_probe {
        http_get {
          path = "/healthz"
        }
        initial_delay_seconds = 5
        period_seconds        = 5
        failure_threshold     = 12
      }
      liveness_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds    = 30
        failure_threshold = 3
      }
      resources {
        limits = {
          cpu    = "2"
          memory = "2Gi"
        }
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GUOGLESTORE_LIVE_MODE"
        value = var.live_mode ? "1" : "0"
      }
      env {
        name  = "LOB_PROFILE"
        value = "ops"
      }
      dynamic "env" {
        for_each = !var.enable_spanner ? [1] : []
        content {
          name  = "ALLOW_LOCAL_SPANNER_FALLBACK"
          value = "1"
        }
      }
      env {
        name  = "OKF_ALLOW_LOCAL_FALLBACK"
        value = var.live_mode ? "0" : "1"
      }
      env {
        name  = "GUOGLESTORE_BUCKET"
        value = var.okf_bucket_name
      }
      env {
        name  = "GEMINI_MODEL_ID"
        value = "gemini-4-neon"
      }
      dynamic "env" {
        for_each = var.ops_a2a_public_url != "" ? [1] : []
        content {
          name  = "A2A_PUBLIC_URL"
          value = var.ops_a2a_public_url
        }
      }
      dynamic "env" {
        for_each = var.cloud_iap_audience != "" ? [1] : []
        content {
          name  = "CLOUD_IAP_AUDIENCE"
          value = var.cloud_iap_audience
        }
      }
      dynamic "env" {
        for_each = (var.hitl_approver_require_email || var.cloud_iap_audience != "") ? [1] : []
        content {
          name  = "HITL_APPROVER_REQUIRE_EMAIL"
          value = "1"
        }
      }
      dynamic "env" {
        for_each = var.hitl_jwt_issuer != "" ? [1] : []
        content {
          name  = "HITL_APPROVER_JWT_ISSUER"
          value = var.hitl_jwt_issuer
        }
      }
      dynamic "env" {
        for_each = (var.ops_hitl_jwt_audience != "" ? var.ops_hitl_jwt_audience : var.hitl_jwt_audience) != "" ? [1] : []
        content {
          name  = "HITL_APPROVER_JWT_AUDIENCE"
          value = var.ops_hitl_jwt_audience != "" ? var.ops_hitl_jwt_audience : var.hitl_jwt_audience
        }
      }
      dynamic "env" {
        for_each = var.enable_ops_requester_jwt_auth && var.enable_hitl_jwt_pubkey_secret ? [1] : []
        content {
          name = "HITL_APPROVER_JWT_PUBLIC_KEY_PEM"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.hitl_jwt_public_key.secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = var.enable_ops_requester_jwt_auth && var.enable_hitl_jwt_public_keys_secret ? [1] : []
        content {
          name = "HITL_APPROVER_JWT_PUBLIC_KEYS_JSON"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.hitl_jwt_public_keys.secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = var.enable_ops_requester_jwt_auth && var.hitl_approver_jwt_jwks_uri != "" ? [1] : []
        content {
          name  = "HITL_APPROVER_JWT_JWKS_URI"
          value = var.hitl_approver_jwt_jwks_uri
        }
      }
      dynamic "env" {
        for_each = var.enable_spanner ? [1] : []
        content {
          name  = "SPANNER_INSTANCE_ID"
          value = google_spanner_instance.ops_graph[0].name
        }
      }
      dynamic "env" {
        for_each = var.enable_spanner ? [1] : []
        content {
          name  = "SPANNER_DATABASE_ID"
          value = google_spanner_database.ops_graph_db[0].name
        }
      }
      dynamic "env" {
        for_each = var.enable_spanner ? [1] : []
        content {
          name  = "SPANNER_DATABASE_ROLE"
          value = "guoglestore_ops_proposer"
        }
      }
    }
  }
}

# Dedicated Deterministic HITL Executor Service (Zero LLM; Spanner FGAC Executor + Optional Cloud SQL Proxy v2 + ERP)
# Gated on ERP auth readiness so Phase-1 bootstrap apply (before secret versions are populated)
# provisions secrets/Spanner/A2A services cleanly without crashing ops_executor on boot.
resource "google_cloud_run_v2_service" "ops_executor" {
  count               = var.enable_spanner && (var.enable_onprem_erp_secret || var.allow_unauthenticated_erp_calls) ? 1 : 0
  name                = "guoglestore-ops-executor-${var.environment}"
  location            = var.region
  ingress             = var.ops_executor_ingress
  deletion_protection = var.environment == "prod"
  depends_on = [
    google_spanner_database_iam_member.ops_executor_fgac_access,
    google_spanner_database_iam_member.ops_executor_role,
    google_secret_manager_secret_iam_member.ops_executor_erp_token_accessor,
    google_secret_manager_secret_iam_member.ops_executor_jwt_pubkey_accessor,
    google_secret_manager_secret_iam_member.ops_executor_jwt_pubkeys_accessor,
    google_secret_manager_secret_iam_member.ops_executor_pg_uri_accessor,
    google_project_iam_member.ops_executor_cloudsql_client,
    google_project_iam_member.ops_executor_cloudsql_instance_user,
    google_sql_user.agent_state_user,
  ]

  lifecycle {
    precondition {
      condition     = var.environment != "prod" || !endswith(trimsuffix(var.onprem_erp_base_url, "/"), ".example.com")
      error_message = "Production ops_executor cannot target placeholder example.com ERP URL; override onprem_erp_base_url."
    }
  }

  template {
    service_account = google_service_account.ops_executor.email
    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }
    dynamic "vpc_access" {
      for_each = var.vpc_network_id != "" && var.vpc_subnet_name != "" ? [1] : []
      content {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces {
          network    = var.vpc_network_id
          subnetwork = var.vpc_subnet_name
        }
      }
    }
    containers {
      name       = "ops-executor"
      image      = var.container_image
      depends_on = var.enable_cloud_sql ? ["cloud-sql-proxy"] : []
      ports {
        container_port = 8080
      }
      startup_probe {
        http_get {
          path = "/healthz"
        }
        initial_delay_seconds = 5
        period_seconds        = 5
        failure_threshold     = 12
      }
      liveness_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds    = 30
        failure_threshold = 3
      }
      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GUOGLESTORE_LIVE_MODE"
        value = "1"
      }
      env {
        name  = "LOB_PROFILE"
        value = "ops-executor"
      }
      env {
        name  = "ONPREM_ERP_BASE_URL"
        value = var.onprem_erp_base_url
      }
      dynamic "env" {
        for_each = var.hitl_jwt_issuer != "" ? [1] : []
        content {
          name  = "HITL_APPROVER_JWT_ISSUER"
          value = var.hitl_jwt_issuer
        }
      }
      dynamic "env" {
        for_each = var.hitl_jwt_audience != "" ? [1] : []
        content {
          name  = "HITL_APPROVER_JWT_AUDIENCE"
          value = var.hitl_jwt_audience
        }
      }
      dynamic "env" {
        for_each = var.enable_spanner ? [1] : []
        content {
          name  = "SPANNER_INSTANCE_ID"
          value = google_spanner_instance.ops_graph[0].name
        }
      }
      dynamic "env" {
        for_each = var.enable_spanner ? [1] : []
        content {
          name  = "SPANNER_DATABASE_ID"
          value = google_spanner_database.ops_graph_db[0].name
        }
      }
      dynamic "env" {
        for_each = var.enable_spanner ? [1] : []
        content {
          name  = "SPANNER_DATABASE_ROLE"
          value = "guoglestore_ops_executor"
        }
      }
      dynamic "env" {
        for_each = var.enable_onprem_erp_secret ? [1] : []
        content {
          name = "ONPREM_ERP_BEARER_TOKEN"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.onprem_erp_token.secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = var.allow_unauthenticated_erp_calls ? [1] : []
        content {
          name  = "ALLOW_UNAUTHENTICATED_ERP_CALLS"
          value = "1"
        }
      }
      dynamic "env" {
        for_each = (var.hitl_approver_require_email || var.cloud_iap_audience != "") ? [1] : []
        content {
          name  = "HITL_APPROVER_REQUIRE_EMAIL"
          value = "1"
        }
      }
      dynamic "env" {
        for_each = var.hitl_approver_jwt_jwks_uri != "" ? [1] : []
        content {
          name  = "HITL_APPROVER_JWT_JWKS_URI"
          value = var.hitl_approver_jwt_jwks_uri
        }
      }
      dynamic "env" {
        for_each = var.enable_hitl_jwt_pubkey_secret ? [1] : []
        content {
          name = "HITL_APPROVER_JWT_PUBLIC_KEY_PEM"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.hitl_jwt_public_key.secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = var.enable_hitl_jwt_public_keys_secret ? [1] : []
        content {
          name = "HITL_APPROVER_JWT_PUBLIC_KEYS_JSON"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.hitl_jwt_public_keys.secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = var.enable_cloud_sql && var.enable_cloud_sql_uri_secret ? [1] : []
        content {
          name = "HITL_CHECKPOINT_POSTGRES_URI"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.hitl_checkpoint_pg_uri[0].secret_id
              version = "latest"
            }
          }
        }
      }
    }
    # Cloud SQL Auth Proxy v2 sidecar with --auto-iam-authn handles automatic OAuth2 token
    # refresh for the CLOUD_IAM_SERVICE_ACCOUNT PG16 user over 127.0.0.1:5432 (Cloud Run's
    # built-in /cloudsql Unix socket does not perform automatic IAM token refresh).
    dynamic "containers" {
      for_each = var.enable_cloud_sql ? [1] : []
      content {
        name  = "cloud-sql-proxy"
        image = var.cloud_sql_proxy_image
        args = compact([
          "--auto-iam-authn",
          "--structured-logs",
          "--port=5432",
          var.vpc_network_id != "" ? "--private-ip" : "",
          google_sql_database_instance.agent_state[0].connection_name,
        ])
        resources {
          limits = {
            cpu    = "0.5"
            memory = "256Mi"
          }
        }
        startup_probe {
          tcp_socket {
            port = 5432
          }
          initial_delay_seconds = 2
          period_seconds        = 3
          failure_threshold     = 10
        }
      }
    }
  }
}

# 8. Discovery Engine (Gemini Enterprise) Invoker IAM on Both Cloud Run Services
resource "google_cloud_run_v2_service_iam_member" "finance_discovery_invoker" {
  location = google_cloud_run_v2_service.finance_a2a.location
  name     = google_cloud_run_v2_service.finance_a2a.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-discoveryengine.iam.gserviceaccount.com"
}

resource "google_cloud_run_v2_service_iam_member" "ops_discovery_invoker" {
  location = google_cloud_run_v2_service.ops_a2a.location
  name     = google_cloud_run_v2_service.ops_a2a.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-discoveryengine.iam.gserviceaccount.com"
}
