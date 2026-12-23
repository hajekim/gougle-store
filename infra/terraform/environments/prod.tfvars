# Production Hybrid Profile (Cloud + On-Prem ERP via Direct VPC Egress / Cloud Interconnect)
environment              = "prod"
region                   = "us-central1"
min_instances            = 1
max_instances            = 20
enable_spanner           = true
spanner_processing_units = 100
enable_cloud_sql         = true
cloud_sql_tier           = "db-custom-2-7680"
onprem_erp_base_url      = "https://erp.internal.example.com"
