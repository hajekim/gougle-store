# Cost-Minimized Dev / Sandbox Profile (Scale-to-Zero, Non-Live Local Fallback, Spanner/Cloud SQL Off)
# Note: Build container with --build-arg INCLUDE_LOCAL_FIXTURES=1 when enable_spanner = false.
environment      = "dev"
region           = "us-central1"
live_mode        = false
min_instances    = 0
max_instances    = 4
enable_spanner   = false
enable_cloud_sql = false
