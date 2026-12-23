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

# 1. Dedicated LoB Service Accounts (Least Privilege)
resource "google_service_account" "finance_lob" {
  account_id   = "guoglestore-finance-sa"
  display_name = "GuogleStore Finance LoB Agent SA"
  description  = "Dataset-scoped BigQuery Read-Only, bucket-scoped GCS OKF Read-Only, and Vertex AI SA."
}

resource "google_service_account" "ops_lob" {
  account_id   = "guoglestore-ops-sa"
  display_name = "GuogleStore Ops LoB Agent SA"
  description  = "Spanner Graph/OLTP, bucket-scoped GCS OKF Read-Only, Secret Manager, and Vertex AI SA."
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

# 4. Production Operational Graph & OLTP (Cloud Spanner Enterprise — enabled in prod.tfvars)
resource "google_spanner_instance" "ops_graph" {
  count            = var.enable_spanner ? 1 : 0
  name             = "guoglestore-graph"
  config           = "regional-${var.region}"
  display_name     = "GuogleStore Supply Chain Graph & CQRS OLTP"
  edition          = "ENTERPRISE"
  processing_units = var.spanner_processing_units
}

resource "google_spanner_database" "ops_graph_db" {
  count    = var.enable_spanner ? 1 : 0
  instance = google_spanner_instance.ops_graph[0].name
  name     = "guoglestore"
}

resource "google_spanner_database_iam_member" "ops_spanner_user" {
  count    = var.enable_spanner ? 1 : 0
  instance = google_spanner_instance.ops_graph[0].name
  database = google_spanner_database.ops_graph_db[0].name
  role     = "roles/spanner.databaseUser"
  member   = "serviceAccount:${google_service_account.ops_lob.email}"
}

# 5. Production Durable Checkpointer & A2A Task Store (Cloud SQL PostgreSQL — enabled in prod.tfvars)
resource "google_sql_database_instance" "agent_state" {
  count               = var.enable_cloud_sql ? 1 : 0
  name                = "guoglestore-agent-state-${var.environment}"
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = var.environment == "prod"

  settings {
    tier              = var.cloud_sql_tier
    availability_type = var.environment == "prod" ? "REGIONAL" : "ZONAL"
    ip_configuration {
      ipv4_enabled    = var.vpc_network_id == ""
      private_network = var.vpc_network_id != "" ? var.vpc_network_id : null
    }
  }
}

resource "google_sql_database" "agent_state_db" {
  count    = var.enable_cloud_sql ? 1 : 0
  name     = "guoglestore_state"
  instance = google_sql_database_instance.agent_state[0].name
}

# 6. Secret Manager for Hybrid On-Prem ERP Bearer Token
resource "google_secret_manager_secret" "onprem_erp_token" {
  secret_id = "guoglestore-onprem-erp-token-${var.environment}"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "ops_erp_token_accessor" {
  secret_id = google_secret_manager_secret.onprem_erp_token.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.ops_lob.email}"
}

# 7. Dual-LoB Cloud Run v2 Services (Direct VPC Egress for On-Prem ERP Hybrid Connectivity)
resource "google_cloud_run_v2_service" "finance_a2a" {
  name     = "guoglestore-finance-a2a-${var.environment}"
  location = var.region
  ingress  = var.cloud_run_ingress

  template {
    service_account = google_service_account.finance_lob.email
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
      image = var.container_image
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
        value = "1"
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
        value = "gemini-3.8-flash"
      }
    }
  }
}

resource "google_cloud_run_v2_service" "ops_a2a" {
  name       = "guoglestore-ops-a2a-${var.environment}"
  location   = var.region
  ingress    = var.cloud_run_ingress
  depends_on = [google_secret_manager_secret_iam_member.ops_erp_token_accessor]

  template {
    service_account = google_service_account.ops_lob.email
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
      image = var.container_image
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
        value = "1"
      }
      env {
        name  = "LOB_PROFILE"
        value = "ops"
      }
      env {
        name  = "GUOGLESTORE_BUCKET"
        value = var.okf_bucket_name
      }
      env {
        name  = "GEMINI_MODEL_ID"
        value = "gemini-4-neon"
      }
      env {
        name  = "ONPREM_ERP_BASE_URL"
        value = var.onprem_erp_base_url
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
