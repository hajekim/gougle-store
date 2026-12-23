# Production Hybrid Profile (Cloud + On-Prem ERP via Direct VPC Egress / Cloud Interconnect)
# Set enable_cloud_sql = true ONLY when deploying a stateful LangGraph build_hitl_action_graph() worker
# using PostgresSaver (ops_executor persists ActionProposals directly in Cloud Spanner Enterprise OLTP).
environment              = "prod"
region                   = "us-central1"
live_mode                = true
min_instances            = 1
max_instances            = 20
enable_spanner           = true
spanner_processing_units = 100
enable_cloud_sql         = false
cloud_sql_tier           = "db-custom-2-7680"
onprem_erp_base_url      = "https://erp.internal.example.com"
