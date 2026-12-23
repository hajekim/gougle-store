output "finance_a2a_url" {
  description = "Cloud Run URL for GuogleStore Finance LoB A2A service."
  value       = google_cloud_run_v2_service.finance_a2a.uri
}

output "ops_a2a_url" {
  description = "Cloud Run URL for GuogleStore Ops LoB A2A service."
  value       = google_cloud_run_v2_service.ops_a2a.uri
}

output "finance_service_account" {
  description = "Dedicated Finance LoB service account email."
  value       = google_service_account.finance_lob.email
}

output "ops_service_account" {
  description = "Dedicated Ops LoB service account email."
  value       = google_service_account.ops_lob.email
}
