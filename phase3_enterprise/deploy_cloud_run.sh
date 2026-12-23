#!/usr/bin/env bash
set -euo pipefail

GOOGLE_CLOUD_PROJECT="${GOOGLE_CLOUD_PROJECT:-${PROJECT_ID:-}}"
GUOGLESTORE_BUCKET="${GUOGLESTORE_BUCKET:-${GCS_BUCKET:-}}"
: "${GOOGLE_CLOUD_PROJECT:?GOOGLE_CLOUD_PROJECT (or PROJECT_ID) must be set}"

REGION="${CLOUD_RUN_REGION:-${REGION:-us-central1}}"
SERVICE_NAME="${CLOUD_RUN_SERVICE:-guoglestore-a2a-agent}"
LOB_PROFILE="${LOB_PROFILE:-all}"
AR_REPO="${ARTIFACT_REGISTRY_REPO:-guoglestore-apps}"
VERTEX_LOCATION="${VERTEX_LOCATION:-global}"
SPANNER_INSTANCE_ID="${SPANNER_INSTANCE_ID:-}"
SPANNER_DATABASE_ID="${SPANNER_DATABASE_ID:-}"
OPS_GEMINI_MODEL_ID="${OPS_GEMINI_MODEL_ID:-}"
ONPREM_ERP_BASE_URL="${ONPREM_ERP_BASE_URL:-}"
MIN_INSTANCES="${MIN_INSTANCES:-0}"
MAX_INSTANCES="${MAX_INSTANCES:-10}"

case "${LOB_PROFILE}" in
  finance)
    : "${GUOGLESTORE_BUCKET:?GUOGLESTORE_BUCKET (or GCS_BUCKET) must be set for LOB_PROFILE=finance}"
    DEFAULT_MODEL_ID="gemini-3.8-flash"
    RUNTIME_SA_ID="guoglestore-finance-sa"
    SA_DISPLAY_NAME="GuogleStore Finance LoB Agent SA"
    SA_DESCRIPTION="Least-privilege runtime SA for GuogleStore Finance LoB (BigQuery, GCS, Vertex AI only)"
    IAM_ROLES=(
      "roles/bigquery.jobUser"
      "roles/bigquery.dataViewer"
      "roles/aiplatform.user"
    )
    ;;
  ops)
    DEFAULT_MODEL_ID="gemini-4-neon"
    RUNTIME_SA_ID="guoglestore-ops-sa"
    SA_DISPLAY_NAME="GuogleStore Ops LoB Agent SA"
    SA_DESCRIPTION="Least-privilege runtime SA for GuogleStore Ops LoB (Spanner, Vertex AI, bucket-scoped OKF read)"
    IAM_ROLES=(
      "roles/spanner.databaseUser"
      "roles/aiplatform.user"
    )
    ;;
  all)
    : "${GUOGLESTORE_BUCKET:?GUOGLESTORE_BUCKET (or GCS_BUCKET) must be set for LOB_PROFILE=all}"
    DEFAULT_MODEL_ID="gemini-3.8-flash"
    RUNTIME_SA_ID="guoglestore-a2a-sa"
    SA_DISPLAY_NAME="GuogleStore Enterprise A2A Agent SA"
    SA_DESCRIPTION="Custom runtime SA for combined GuogleStore A2A profile"
    IAM_ROLES=(
      "roles/bigquery.jobUser"
      "roles/bigquery.dataViewer"
      "roles/spanner.databaseUser"
      "roles/aiplatform.user"
    )
    ;;
  *)
    echo "Unsupported LOB_PROFILE=${LOB_PROFILE}; expected one of: finance, ops, all" >&2
    exit 1
    ;;
esac

GEMINI_MODEL_ID="${GEMINI_MODEL_ID:-${DEFAULT_MODEL_ID}}"
RUNTIME_SA="${RUNTIME_SA_ID}@${GOOGLE_CLOUD_PROJECT}.iam.gserviceaccount.com"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT_NUMBER="$(gcloud projects describe "${GOOGLE_CLOUD_PROJECT}" --format="value(projectNumber)")"
IMAGE_TAG="${IMAGE_TAG:-$(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || echo manual)}"
IMAGE_URI="${REGION}-docker.pkg.dev/${GOOGLE_CLOUD_PROJECT}/${AR_REPO}/${SERVICE_NAME}:${IMAGE_TAG}"

echo "==> Ensuring dedicated LoB service account ${RUNTIME_SA} (profile=${LOB_PROFILE})"
if ! gcloud iam service-accounts describe "${RUNTIME_SA}" \
  --project="${GOOGLE_CLOUD_PROJECT}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${RUNTIME_SA_ID}" \
    --quiet \
    --project="${GOOGLE_CLOUD_PROJECT}" \
    --display-name="${SA_DISPLAY_NAME}" \
    --description="${SA_DESCRIPTION}"
fi

echo "==> Granting least-privilege ${LOB_PROFILE} IAM roles to ${RUNTIME_SA}"
for ROLE in "${IAM_ROLES[@]}"; do
  gcloud projects add-iam-policy-binding "${GOOGLE_CLOUD_PROJECT}" \
    --quiet \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="${ROLE}" \
    --condition=None >/dev/null
done

if [[ -n "${GUOGLESTORE_BUCKET}" ]]; then
  echo "==> Granting bucket-scoped roles/storage.objectViewer on gs://${GUOGLESTORE_BUCKET} to ${RUNTIME_SA}"
  gcloud storage buckets add-iam-policy-binding "gs://${GUOGLESTORE_BUCKET}" \
    --quiet \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="roles/storage.objectViewer" >/dev/null
fi

echo "==> Ensuring Artifact Registry repository ${AR_REPO} in ${REGION}"
if ! gcloud artifacts repositories describe "${AR_REPO}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --location="${REGION}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${AR_REPO}" \
    --quiet \
    --project="${GOOGLE_CLOUD_PROJECT}" \
    --location="${REGION}" \
    --repository-format=docker \
    --description="GuogleStore Enterprise Retail A2A container images"
fi

echo "==> Building container image ${IMAGE_URI} via Cloud Build"
CLOUD_BUILD_CONFIG="$(mktemp /tmp/guoglestore-cloudbuild-XXXXXX.yaml)"
trap 'rm -f "${CLOUD_BUILD_CONFIG}"' EXIT
cat > "${CLOUD_BUILD_CONFIG}" <<EOF
steps:
  - name: "gcr.io/cloud-builders/docker"
    args:
      - "build"
      - "-f"
      - "phase3_enterprise/Dockerfile"
      - "-t"
      - "${IMAGE_URI}"
      - "."
images:
  - "${IMAGE_URI}"
EOF

gcloud builds submit "${REPO_ROOT}" \
  --quiet \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --config="${CLOUD_BUILD_CONFIG}"

ENV_VARS="GOOGLE_CLOUD_PROJECT=${GOOGLE_CLOUD_PROJECT},GUOGLESTORE_LIVE_MODE=1,LOB_PROFILE=${LOB_PROFILE},VERTEX_LOCATION=${VERTEX_LOCATION},GEMINI_MODEL_ID=${GEMINI_MODEL_ID}"
if [[ -n "${GUOGLESTORE_BUCKET}" ]]; then
  ENV_VARS="${ENV_VARS},GUOGLESTORE_BUCKET=${GUOGLESTORE_BUCKET}"
fi
if [[ -n "${OPS_GEMINI_MODEL_ID}" ]]; then
  ENV_VARS="${ENV_VARS},OPS_GEMINI_MODEL_ID=${OPS_GEMINI_MODEL_ID}"
fi
if [[ -n "${SPANNER_INSTANCE_ID}" ]]; then
  ENV_VARS="${ENV_VARS},SPANNER_INSTANCE_ID=${SPANNER_INSTANCE_ID}"
fi
if [[ -n "${SPANNER_DATABASE_ID}" ]]; then
  ENV_VARS="${ENV_VARS},SPANNER_DATABASE_ID=${SPANNER_DATABASE_ID}"
fi
if [[ -n "${ONPREM_ERP_BASE_URL}" ]]; then
  ENV_VARS="${ENV_VARS},ONPREM_ERP_BASE_URL=${ONPREM_ERP_BASE_URL}"
fi

echo "==> Deploying Cloud Run service ${SERVICE_NAME} (${REGION}) with SA ${RUNTIME_SA}"
gcloud run deploy "${SERVICE_NAME}" \
  --quiet \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --image="${IMAGE_URI}" \
  --service-account="${RUNTIME_SA}" \
  --no-allow-unauthenticated \
  --memory=2Gi \
  --cpu=2 \
  --min-instances="${MIN_INSTANCES}" \
  --max-instances="${MAX_INSTANCES}" \
  --timeout=300 \
  --set-env-vars="${ENV_VARS}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --format="value(status.url)")"

echo "==> Updating A2A_PUBLIC_URL=${SERVICE_URL}"
gcloud run services update "${SERVICE_NAME}" \
  --quiet \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --update-env-vars="A2A_PUBLIC_URL=${SERVICE_URL}"

DISCOVERY_SA="service-${PROJECT_NUMBER}@gcp-sa-discoveryengine.iam.gserviceaccount.com"

echo "==> Granting roles/run.invoker on ${SERVICE_NAME} to ${DISCOVERY_SA}"
gcloud run services add-iam-policy-binding "${SERVICE_NAME}" \
  --quiet \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --member="serviceAccount:${DISCOVERY_SA}" \
  --role="roles/run.invoker" >/dev/null

echo "==> Cloud Run deployment complete"
echo "CLOUD_RUN_URL=${SERVICE_URL}"
echo "RUNTIME_SA=${RUNTIME_SA}"
