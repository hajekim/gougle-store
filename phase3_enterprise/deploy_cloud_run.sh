#!/usr/bin/env bash
set -euo pipefail

GOOGLE_CLOUD_PROJECT="${GOOGLE_CLOUD_PROJECT:-${PROJECT_ID:-}}"
GUOGLESTORE_BUCKET="${GUOGLESTORE_BUCKET:-${GCS_BUCKET:-}}"
: "${GOOGLE_CLOUD_PROJECT:?GOOGLE_CLOUD_PROJECT (or PROJECT_ID) must be set}"
: "${GUOGLESTORE_BUCKET:?GUOGLESTORE_BUCKET (or GCS_BUCKET) must be set}"

REGION="${CLOUD_RUN_REGION:-${REGION:-us-central1}}"
SERVICE_NAME="${CLOUD_RUN_SERVICE:-guoglestore-a2a-agent}"
LOB_PROFILE="${LOB_PROFILE:-all}"
AR_REPO="${ARTIFACT_REGISTRY_REPO:-guoglestore-apps}"
VERTEX_LOCATION="${VERTEX_LOCATION:-global}"
GEMINI_MODEL_ID="${GEMINI_MODEL_ID:-gemini-3.8-flash}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT_NUMBER="$(gcloud projects describe "${GOOGLE_CLOUD_PROJECT}" --format="value(projectNumber)")"
IMAGE_URI="${REGION}-docker.pkg.dev/${GOOGLE_CLOUD_PROJECT}/${AR_REPO}/${SERVICE_NAME}:latest"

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

echo "==> Deploying Cloud Run service ${SERVICE_NAME} (${REGION})"
gcloud run deploy "${SERVICE_NAME}" \
  --quiet \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --image="${IMAGE_URI}" \
  --no-allow-unauthenticated \
  --memory=2Gi \
  --cpu=2 \
  --timeout=300 \
  --set-env-vars="GOOGLE_CLOUD_PROJECT=${GOOGLE_CLOUD_PROJECT},GUOGLESTORE_BUCKET=${GUOGLESTORE_BUCKET},GUOGLESTORE_LIVE_MODE=1,LOB_PROFILE=${LOB_PROFILE},VERTEX_LOCATION=${VERTEX_LOCATION},GEMINI_MODEL_ID=${GEMINI_MODEL_ID}"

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

RUNTIME_SA="$(gcloud run services describe "${SERVICE_NAME}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --format="value(spec.template.spec.serviceAccountName)")"
if [[ -z "${RUNTIME_SA}" ]]; then
  RUNTIME_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
fi

DISCOVERY_SA="service-${PROJECT_NUMBER}@gcp-sa-discoveryengine.iam.gserviceaccount.com"

echo "==> Granting roles/run.invoker on ${SERVICE_NAME} to ${DISCOVERY_SA}"
gcloud run services add-iam-policy-binding "${SERVICE_NAME}" \
  --quiet \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --member="serviceAccount:${DISCOVERY_SA}" \
  --role="roles/run.invoker" >/dev/null

echo "==> Granting BigQuery, Storage, and Vertex AI roles to runtime SA ${RUNTIME_SA}"
for ROLE in roles/bigquery.jobUser roles/bigquery.dataViewer roles/storage.objectViewer roles/aiplatform.user; do
  gcloud projects add-iam-policy-binding "${GOOGLE_CLOUD_PROJECT}" \
    --quiet \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="${ROLE}" \
    --condition=None >/dev/null
done

echo "==> Cloud Run deployment complete"
echo "CLOUD_RUN_URL=${SERVICE_URL}"
