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
SPANNER_DATABASE_ID="${SPANNER_DATABASE_ID:-guoglestore}"
SPANNER_FGAC_ENABLED="${SPANNER_FGAC_ENABLED:-1}"
SPANNER_DATABASE_ROLE="${SPANNER_DATABASE_ROLE:-}"
HITL_CHECKPOINT_DB_PATH="${HITL_CHECKPOINT_DB_PATH:-}"
HITL_CHECKPOINT_POSTGRES_URI_SECRET_NAME="${HITL_CHECKPOINT_POSTGRES_URI_SECRET_NAME:-}"
CLOUDSQL_INSTANCE_CONNECTION_NAME="${CLOUDSQL_INSTANCE_CONNECTION_NAME:-}"
HITL_APPROVER_JWT_PUBLIC_KEY_SECRET_NAME="${HITL_APPROVER_JWT_PUBLIC_KEY_SECRET_NAME:-}"
HITL_APPROVER_JWT_PUBLIC_KEYS_SECRET_NAME="${HITL_APPROVER_JWT_PUBLIC_KEYS_SECRET_NAME:-}"
HITL_APPROVER_JWT_JWKS_URI="${HITL_APPROVER_JWT_JWKS_URI:-}"
HITL_APPROVER_JWT_SECRET_NAME="${HITL_APPROVER_JWT_SECRET_NAME:-}"
HITL_APPROVER_JWT_ISSUER="${HITL_APPROVER_JWT_ISSUER:-}"
HITL_APPROVER_JWT_AUDIENCE="${HITL_APPROVER_JWT_AUDIENCE:-}"
HITL_APPROVER_REQUIRE_EMAIL="${HITL_APPROVER_REQUIRE_EMAIL:-}"
CLOUD_IAP_AUDIENCE="${CLOUD_IAP_AUDIENCE:-}"
OKF_ALLOW_LOCAL_FALLBACK="${OKF_ALLOW_LOCAL_FALLBACK:-}"
CLOUD_RUN_INGRESS="${CLOUD_RUN_INGRESS:-}"
ONPREM_ERP_BEARER_TOKEN_SECRET_NAME="${ONPREM_ERP_BEARER_TOKEN_SECRET_NAME:-}"
ALLOW_UNAUTHENTICATED_ERP_CALLS="${ALLOW_UNAUTHENTICATED_ERP_CALLS:-}"
ALLOW_EPHEMERAL_MEMORY_CHECKPOINTER="${ALLOW_EPHEMERAL_MEMORY_CHECKPOINTER:-}"
ALLOW_LOCAL_SPANNER_FALLBACK="${ALLOW_LOCAL_SPANNER_FALLBACK:-}"
ALLOW_STUB_ACTION_EXECUTOR="${ALLOW_STUB_ACTION_EXECUTOR:-}"
INCLUDE_LOCAL_FIXTURES="${INCLUDE_LOCAL_FIXTURES:-0}"
OPS_GEMINI_MODEL_ID="${OPS_GEMINI_MODEL_ID:-}"
ONPREM_ERP_BASE_URL="${ONPREM_ERP_BASE_URL:-}"
MIN_INSTANCES="${MIN_INSTANCES:-0}"
MAX_INSTANCES="${MAX_INSTANCES:-10}"
BQ_ALLOWED_DATASETS=("guoglestore_raw" "guoglestore_mart" "AGENTS")
GRANT_BQ_DATASETS=0
GRANT_SPANNER_DB=0
GRANT_DISCOVERY_INVOKER=1
TMP_FILES=()

cleanup_tmp() {
  for f in "${TMP_FILES[@]:-}"; do
    [[ -n "${f}" ]] && rm -f "${f}"
  done
}
trap cleanup_tmp EXIT

case "${LOB_PROFILE}" in
  finance)
    : "${GUOGLESTORE_BUCKET:?GUOGLESTORE_BUCKET (or GCS_BUCKET) must be set for LOB_PROFILE=finance}"
    DEFAULT_MODEL_ID="gemini-4-hydrogen"
    RUNTIME_SA_ID="guoglestore-finance-sa"
    SA_DISPLAY_NAME="GuogleStore Finance LoB Agent SA"
    SA_DESCRIPTION="Least-privilege runtime SA for GuogleStore Finance LoB (dataset-scoped BQ, bucket-scoped GCS, Vertex AI)"
    IAM_ROLES=(
      "roles/bigquery.jobUser"
      "roles/aiplatform.user"
    )
    GRANT_BQ_DATASETS=1
    ;;
  ops)
    : "${GUOGLESTORE_BUCKET:?GUOGLESTORE_BUCKET (or GCS_BUCKET) must be set for LOB_PROFILE=ops}"
    if [[ -z "${SPANNER_INSTANCE_ID}" && "${ALLOW_LOCAL_SPANNER_FALLBACK}" != "1" && "${ALLOW_LOCAL_SPANNER_FALLBACK}" != "true" ]]; then
      echo "SPANNER_INSTANCE_ID must be set for LOB_PROFILE=ops (or set ALLOW_LOCAL_SPANNER_FALLBACK=1 with INCLUDE_LOCAL_FIXTURES=1 for zero-billing post-teardown demos)." >&2
      exit 1
    fi
    DEFAULT_MODEL_ID="gemini-4-neon"
    RUNTIME_SA_ID="guoglestore-ops-sa"
    SA_DISPLAY_NAME="GuogleStore Ops Proposer Agent SA"
    SA_DESCRIPTION="Least-privilege Proposer SA for GuogleStore Ops LoB (Spanner FGAC guoglestore_ops_proposer, Vertex AI, GCS OKF read)"
    SPANNER_DATABASE_ROLE="${SPANNER_DATABASE_ROLE:-guoglestore_ops_proposer}"
    IAM_ROLES=(
      "roles/aiplatform.user"
    )
    GRANT_SPANNER_DB=1
    ;;
  ops-executor)
    : "${SPANNER_INSTANCE_ID:?SPANNER_INSTANCE_ID must be set for LOB_PROFILE=ops-executor}"
    if [[ -z "${ONPREM_ERP_BASE_URL}" && "${ALLOW_STUB_ACTION_EXECUTOR}" != "1" && "${ALLOW_STUB_ACTION_EXECUTOR}" != "true" ]]; then
      echo "ONPREM_ERP_BASE_URL (https://...) must be set for LOB_PROFILE=ops-executor (or set ALLOW_STUB_ACTION_EXECUTOR=1 for dry-run verification)." >&2
      exit 1
    fi
    if [[ -n "${ONPREM_ERP_BASE_URL}" && -z "${ONPREM_ERP_BEARER_TOKEN_SECRET_NAME}" && "${ALLOW_UNAUTHENTICATED_ERP_CALLS}" != "1" && "${ALLOW_UNAUTHENTICATED_ERP_CALLS}" != "true" ]]; then
      echo "ONPREM_ERP_BEARER_TOKEN_SECRET_NAME must be set when ONPREM_ERP_BASE_URL is configured (or set ALLOW_UNAUTHENTICATED_ERP_CALLS=1 for mTLS/PSC)." >&2
      exit 1
    fi
    DEFAULT_MODEL_ID="none"
    RUNTIME_SA_ID="guoglestore-ops-exec-sa"
    SA_DISPLAY_NAME="GuogleStore Ops Deterministic Executor SA"
    SA_DESCRIPTION="Dedicated HITL Executor SA (Spanner FGAC guoglestore_ops_executor, Secret Manager, Cloud SQL; zero LLM access)"
    SPANNER_DATABASE_ROLE="${SPANNER_DATABASE_ROLE:-guoglestore_ops_executor}"
    IAM_ROLES=()
    if [[ -n "${CLOUDSQL_INSTANCE_CONNECTION_NAME}" ]]; then
      IAM_ROLES+=("roles/cloudsql.client")
    fi
    GRANT_SPANNER_DB=1
    GRANT_DISCOVERY_INVOKER=0
    ;;
  all)
    : "${GUOGLESTORE_BUCKET:?GUOGLESTORE_BUCKET (or GCS_BUCKET) must be set for LOB_PROFILE=all}"
    if [[ -z "${SPANNER_INSTANCE_ID}" && "${INCLUDE_LOCAL_FIXTURES}" != "1" && "${INCLUDE_LOCAL_FIXTURES}" != "true" ]]; then
      echo "SPANNER_INSTANCE_ID must be set for LOB_PROFILE=all (or set INCLUDE_LOCAL_FIXTURES=1 for a local-fixture demo image)." >&2
      exit 1
    fi
    DEFAULT_MODEL_ID="gemini-4-hydrogen"
    RUNTIME_SA_ID="guoglestore-a2a-sa"
    SA_DISPLAY_NAME="GuogleStore Enterprise A2A Agent SA"
    SA_DESCRIPTION="Custom runtime SA for combined GuogleStore A2A demo profile (dataset-scoped BQ, Spanner FGAC proposer)"
    SPANNER_DATABASE_ROLE="${SPANNER_DATABASE_ROLE:-guoglestore_ops_proposer}"
    IAM_ROLES=(
      "roles/bigquery.jobUser"
      "roles/aiplatform.user"
    )
    GRANT_BQ_DATASETS=1
    GRANT_SPANNER_DB=1
    ;;
  *)
    echo "Unsupported LOB_PROFILE=${LOB_PROFILE}; expected one of: finance, ops, ops-executor, all" >&2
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

echo "==> Granting least-privilege ${LOB_PROFILE} project-level IAM roles to ${RUNTIME_SA}"
for ROLE in "${IAM_ROLES[@]}"; do
  gcloud projects add-iam-policy-binding "${GOOGLE_CLOUD_PROJECT}" \
    --quiet \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="${ROLE}" \
    --condition=None >/dev/null
done

if [[ "${GRANT_BQ_DATASETS}" == "1" ]]; then
  echo "==> Granting dataset-scoped roles/bigquery.dataViewer to ${RUNTIME_SA} (zero project-wide dataViewer)"
  for DS in "${BQ_ALLOWED_DATASETS[@]}"; do
    DS_JSON="$(mktemp /tmp/guoglestore-bq-ds-XXXXXX.json)"
    TMP_FILES+=("${DS_JSON}")
    bq show --format=prettyjson "${GOOGLE_CLOUD_PROJECT}:${DS}" > "${DS_JSON}"
    python3 - "${DS_JSON}" "${RUNTIME_SA}" << 'PYEOF'
import json, sys
path, sa = sys.argv[1], sys.argv[2]
doc = json.load(open(path, encoding="utf-8"))
access = doc.setdefault("access", [])
already = any(
    entry.get("userByEmail") == sa
    and entry.get("role") in ("READER", "roles/bigquery.dataViewer")
    for entry in access
)
if not already:
    access.append({"role": "roles/bigquery.dataViewer", "userByEmail": sa})
with open(path, "w", encoding="utf-8") as f:
    json.dump(doc, f, indent=2)
PYEOF
    bq update --source "${DS_JSON}" "${GOOGLE_CLOUD_PROJECT}:${DS}" >/dev/null
    rm -f "${DS_JSON}"
  done
fi

if [[ "${GRANT_SPANNER_DB}" == "1" && -n "${SPANNER_INSTANCE_ID}" ]]; then
  if [[ "${SPANNER_FGAC_ENABLED}" == "1" ]]; then
    echo "==> Granting Spanner FGAC single role (${SPANNER_DATABASE_ROLE}) on ${SPANNER_INSTANCE_ID}/${SPANNER_DATABASE_ID} to ${RUNTIME_SA}"
    gcloud spanner databases add-iam-policy-binding "${SPANNER_DATABASE_ID}" \
      --quiet \
      --project="${GOOGLE_CLOUD_PROJECT}" \
      --instance="${SPANNER_INSTANCE_ID}" \
      --member="serviceAccount:${RUNTIME_SA}" \
      --role="roles/spanner.fineGrainedAccessUser" \
      --condition=None >/dev/null
    gcloud spanner databases add-iam-policy-binding "${SPANNER_DATABASE_ID}" \
      --quiet \
      --project="${GOOGLE_CLOUD_PROJECT}" \
      --instance="${SPANNER_INSTANCE_ID}" \
      --member="serviceAccount:${RUNTIME_SA}" \
      --role="roles/spanner.databaseRoleUser" \
      --condition="expression=resource.type == \"spanner.googleapis.com/DatabaseRole\" && resource.name.endsWith(\"/databaseRoles/${SPANNER_DATABASE_ROLE}\"),title=guoglestore_${SPANNER_DATABASE_ROLE}_fgac" >/dev/null
  else
    echo "==> Granting DB-scoped roles/spanner.databaseUser on ${SPANNER_INSTANCE_ID}/${SPANNER_DATABASE_ID}"
    gcloud spanner databases add-iam-policy-binding "${SPANNER_DATABASE_ID}" \
      --quiet \
      --project="${GOOGLE_CLOUD_PROJECT}" \
      --instance="${SPANNER_INSTANCE_ID}" \
      --member="serviceAccount:${RUNTIME_SA}" \
      --role="roles/spanner.databaseUser" \
      --condition=None >/dev/null
  fi
fi

if [[ -n "${GUOGLESTORE_BUCKET}" && "${LOB_PROFILE}" != "ops-executor" ]]; then
  echo "==> Granting bucket-scoped roles/storage.objectViewer on gs://${GUOGLESTORE_BUCKET} to ${RUNTIME_SA}"
  gcloud storage buckets add-iam-policy-binding "gs://${GUOGLESTORE_BUCKET}" \
    --quiet \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="roles/storage.objectViewer" \
    --condition=None >/dev/null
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
TMP_FILES+=("${CLOUD_BUILD_CONFIG}")
cat > "${CLOUD_BUILD_CONFIG}" <<EOF
steps:
  - name: "gcr.io/cloud-builders/docker"
    args:
      - "build"
      - "-f"
      - "phase3_enterprise/Dockerfile"
      - "--build-arg"
      - "INCLUDE_LOCAL_FIXTURES=${INCLUDE_LOCAL_FIXTURES}"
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

EXISTING_URL="$(gcloud run services describe "${SERVICE_NAME}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --format="value(status.url)" 2>/dev/null || true)"

ENV_VARS="GOOGLE_CLOUD_PROJECT=${GOOGLE_CLOUD_PROJECT},GUOGLESTORE_LIVE_MODE=1,LOB_PROFILE=${LOB_PROFILE}"
if [[ "${LOB_PROFILE}" != "ops-executor" ]]; then
  ENV_VARS="${ENV_VARS},VERTEX_LOCATION=${VERTEX_LOCATION},GEMINI_MODEL_ID=${GEMINI_MODEL_ID}"
fi
if [[ -n "${EXISTING_URL}" ]]; then
  ENV_VARS="${ENV_VARS},A2A_PUBLIC_URL=${EXISTING_URL}"
fi
if [[ -n "${GUOGLESTORE_BUCKET}" && "${LOB_PROFILE}" != "ops-executor" ]]; then
  ENV_VARS="${ENV_VARS},GUOGLESTORE_BUCKET=${GUOGLESTORE_BUCKET}"
fi
if [[ -n "${OPS_GEMINI_MODEL_ID}" ]]; then
  ENV_VARS="${ENV_VARS},OPS_GEMINI_MODEL_ID=${OPS_GEMINI_MODEL_ID}"
fi
if [[ -n "${SPANNER_INSTANCE_ID}" ]]; then
  ENV_VARS="${ENV_VARS},SPANNER_INSTANCE_ID=${SPANNER_INSTANCE_ID},SPANNER_DATABASE_ID=${SPANNER_DATABASE_ID}"
  if [[ "${SPANNER_FGAC_ENABLED}" == "1" && -n "${SPANNER_DATABASE_ROLE}" ]]; then
    ENV_VARS="${ENV_VARS},SPANNER_DATABASE_ROLE=${SPANNER_DATABASE_ROLE}"
  fi
fi
if [[ -n "${HITL_CHECKPOINT_DB_PATH}" ]]; then
  ENV_VARS="${ENV_VARS},HITL_CHECKPOINT_DB_PATH=${HITL_CHECKPOINT_DB_PATH}"
fi
if [[ -n "${ALLOW_EPHEMERAL_MEMORY_CHECKPOINTER}" ]]; then
  ENV_VARS="${ENV_VARS},ALLOW_EPHEMERAL_MEMORY_CHECKPOINTER=${ALLOW_EPHEMERAL_MEMORY_CHECKPOINTER}"
fi
if [[ -n "${ALLOW_LOCAL_SPANNER_FALLBACK}" ]]; then
  ENV_VARS="${ENV_VARS},ALLOW_LOCAL_SPANNER_FALLBACK=${ALLOW_LOCAL_SPANNER_FALLBACK}"
fi
if [[ -n "${ALLOW_STUB_ACTION_EXECUTOR}" && "${LOB_PROFILE}" == "ops-executor" ]]; then
  ENV_VARS="${ENV_VARS},ALLOW_STUB_ACTION_EXECUTOR=${ALLOW_STUB_ACTION_EXECUTOR}"
fi
if [[ -n "${ONPREM_ERP_BASE_URL}" && "${LOB_PROFILE}" == "ops-executor" ]]; then
  ENV_VARS="${ENV_VARS},ONPREM_ERP_BASE_URL=${ONPREM_ERP_BASE_URL}"
fi
if [[ -n "${ALLOW_UNAUTHENTICATED_ERP_CALLS}" && "${LOB_PROFILE}" == "ops-executor" ]]; then
  ENV_VARS="${ENV_VARS},ALLOW_UNAUTHENTICATED_ERP_CALLS=${ALLOW_UNAUTHENTICATED_ERP_CALLS}"
fi
if [[ "${LOB_PROFILE}" == "ops" ]]; then
  ENV_VARS="${ENV_VARS},OKF_ALLOW_LOCAL_FALLBACK=${OKF_ALLOW_LOCAL_FALLBACK:-0}"
elif [[ -n "${OKF_ALLOW_LOCAL_FALLBACK}" ]]; then
  ENV_VARS="${ENV_VARS},OKF_ALLOW_LOCAL_FALLBACK=${OKF_ALLOW_LOCAL_FALLBACK}"
fi
if [[ -n "${HITL_APPROVER_JWT_ISSUER}" ]]; then
  ENV_VARS="${ENV_VARS},HITL_APPROVER_JWT_ISSUER=${HITL_APPROVER_JWT_ISSUER}"
fi
if [[ -n "${HITL_APPROVER_JWT_AUDIENCE}" ]]; then
  ENV_VARS="${ENV_VARS},HITL_APPROVER_JWT_AUDIENCE=${HITL_APPROVER_JWT_AUDIENCE}"
fi
if [[ -n "${HITL_APPROVER_JWT_JWKS_URI}" && ( "${LOB_PROFILE}" == "ops" || "${LOB_PROFILE}" == "ops-executor" ) ]]; then
  ENV_VARS="${ENV_VARS},HITL_APPROVER_JWT_JWKS_URI=${HITL_APPROVER_JWT_JWKS_URI}"
fi
if [[ -n "${HITL_APPROVER_REQUIRE_EMAIL}" && ( "${LOB_PROFILE}" == "ops" || "${LOB_PROFILE}" == "ops-executor" ) ]]; then
  ENV_VARS="${ENV_VARS},HITL_APPROVER_REQUIRE_EMAIL=${HITL_APPROVER_REQUIRE_EMAIL}"
elif [[ -n "${CLOUD_IAP_AUDIENCE}" && ( "${LOB_PROFILE}" == "ops" || "${LOB_PROFILE}" == "ops-executor" ) ]]; then
  ENV_VARS="${ENV_VARS},HITL_APPROVER_REQUIRE_EMAIL=1"
fi
if [[ -n "${CLOUD_IAP_AUDIENCE}" ]]; then
  ENV_VARS="${ENV_VARS},CLOUD_IAP_AUDIENCE=${CLOUD_IAP_AUDIENCE}"
fi

SECRET_MAPPINGS=()
# Non-secret RS256 public key(s) may be mounted on ops (to verify Bearer JWT proposed_by for SoD)
# as well as ops-executor (to verify approver JWTs on /decision and /reconcile).
if [[ "${LOB_PROFILE}" == "ops" || "${LOB_PROFILE}" == "ops-executor" ]]; then
  if [[ -n "${HITL_APPROVER_JWT_PUBLIC_KEY_SECRET_NAME}" ]]; then
    gcloud secrets add-iam-policy-binding "${HITL_APPROVER_JWT_PUBLIC_KEY_SECRET_NAME}" \
      --quiet --project="${GOOGLE_CLOUD_PROJECT}" \
      --member="serviceAccount:${RUNTIME_SA}" \
      --role="roles/secretmanager.secretAccessor" --condition=None >/dev/null
    SECRET_MAPPINGS+=("HITL_APPROVER_JWT_PUBLIC_KEY_PEM=${HITL_APPROVER_JWT_PUBLIC_KEY_SECRET_NAME}:latest")
  fi
  if [[ -n "${HITL_APPROVER_JWT_PUBLIC_KEYS_SECRET_NAME}" ]]; then
    gcloud secrets add-iam-policy-binding "${HITL_APPROVER_JWT_PUBLIC_KEYS_SECRET_NAME}" \
      --quiet --project="${GOOGLE_CLOUD_PROJECT}" \
      --member="serviceAccount:${RUNTIME_SA}" \
      --role="roles/secretmanager.secretAccessor" --condition=None >/dev/null
    SECRET_MAPPINGS+=("HITL_APPROVER_JWT_PUBLIC_KEYS_JSON=${HITL_APPROVER_JWT_PUBLIC_KEYS_SECRET_NAME}:latest")
  fi
fi
if [[ "${LOB_PROFILE}" == "ops-executor" ]]; then
  if [[ -z "${HITL_APPROVER_JWT_PUBLIC_KEY_SECRET_NAME}" && -z "${HITL_APPROVER_JWT_PUBLIC_KEYS_SECRET_NAME}" && -z "${HITL_APPROVER_JWT_JWKS_URI}" && -n "${HITL_APPROVER_JWT_SECRET_NAME}" ]]; then
    gcloud secrets add-iam-policy-binding "${HITL_APPROVER_JWT_SECRET_NAME}" \
      --quiet --project="${GOOGLE_CLOUD_PROJECT}" \
      --member="serviceAccount:${RUNTIME_SA}" \
      --role="roles/secretmanager.secretAccessor" --condition=None >/dev/null
    SECRET_MAPPINGS+=("HITL_APPROVER_JWT_SECRET=${HITL_APPROVER_JWT_SECRET_NAME}:latest")
  fi
  if [[ -n "${ONPREM_ERP_BEARER_TOKEN_SECRET_NAME}" ]]; then
    gcloud secrets add-iam-policy-binding "${ONPREM_ERP_BEARER_TOKEN_SECRET_NAME}" \
      --quiet --project="${GOOGLE_CLOUD_PROJECT}" \
      --member="serviceAccount:${RUNTIME_SA}" \
      --role="roles/secretmanager.secretAccessor" --condition=None >/dev/null
    SECRET_MAPPINGS+=("ONPREM_ERP_BEARER_TOKEN=${ONPREM_ERP_BEARER_TOKEN_SECRET_NAME}:latest")
  fi
  if [[ -n "${HITL_CHECKPOINT_POSTGRES_URI_SECRET_NAME}" ]]; then
    gcloud secrets add-iam-policy-binding "${HITL_CHECKPOINT_POSTGRES_URI_SECRET_NAME}" \
      --quiet --project="${GOOGLE_CLOUD_PROJECT}" \
      --member="serviceAccount:${RUNTIME_SA}" \
      --role="roles/secretmanager.secretAccessor" --condition=None >/dev/null
    SECRET_MAPPINGS+=("HITL_CHECKPOINT_POSTGRES_URI=${HITL_CHECKPOINT_POSTGRES_URI_SECRET_NAME}:latest")
  fi
fi

DEPLOY_EXTRA_ARGS=()
if (( ${#SECRET_MAPPINGS[@]} > 0 )); then
  JOINED_SECRETS="$(IFS=,; echo "${SECRET_MAPPINGS[*]}")"
  DEPLOY_EXTRA_ARGS+=(--set-secrets="${JOINED_SECRETS}")
fi
if [[ -n "${CLOUD_RUN_INGRESS}" ]]; then
  DEPLOY_EXTRA_ARGS+=(--ingress="${CLOUD_RUN_INGRESS}")
elif [[ "${LOB_PROFILE}" == "ops-executor" ]]; then
  DEPLOY_EXTRA_ARGS+=(--ingress=internal)
fi
if [[ "${LOB_PROFILE}" == "ops-executor" && -n "${CLOUDSQL_INSTANCE_CONNECTION_NAME}" ]]; then
  # For IAM-authenticated PostgreSQL (--auto-iam-authn), deploy with Cloud SQL Auth Proxy v2
  # sidecar (see infra/terraform/main.tf); --add-cloudsql-instances supports password-auth sockets.
  DEPLOY_EXTRA_ARGS+=(--add-cloudsql-instances="${CLOUDSQL_INSTANCE_CONNECTION_NAME}")
fi
if [[ "${LOB_PROFILE}" == "ops-executor" && -n "${VPC_NETWORK:-}" && -n "${VPC_SUBNET:-}" ]]; then
  DEPLOY_EXTRA_ARGS+=(--network="${VPC_NETWORK}" --subnet="${VPC_SUBNET}" --vpc-egress=private-ranges-only)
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
  --set-env-vars="${ENV_VARS}" \
  "${DEPLOY_EXTRA_ARGS[@]}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --region="${REGION}" \
  --format="value(status.url)")"

if [[ "${SERVICE_URL}" != "${EXISTING_URL}" ]]; then
  echo "==> Updating A2A_PUBLIC_URL=${SERVICE_URL}"
  gcloud run services update "${SERVICE_NAME}" \
    --quiet \
    --project="${GOOGLE_CLOUD_PROJECT}" \
    --region="${REGION}" \
    --update-env-vars="A2A_PUBLIC_URL=${SERVICE_URL}"
fi

if [[ "${GRANT_DISCOVERY_INVOKER}" == "1" ]]; then
  DISCOVERY_SA="service-${PROJECT_NUMBER}@gcp-sa-discoveryengine.iam.gserviceaccount.com"
  echo "==> Granting roles/run.invoker on ${SERVICE_NAME} to ${DISCOVERY_SA}"
  gcloud run services add-iam-policy-binding "${SERVICE_NAME}" \
    --quiet \
    --project="${GOOGLE_CLOUD_PROJECT}" \
    --region="${REGION}" \
    --member="serviceAccount:${DISCOVERY_SA}" \
    --role="roles/run.invoker" \
    --condition=None >/dev/null
fi

echo "==> Cloud Run deployment complete"
echo "CLOUD_RUN_URL=${SERVICE_URL}"
echo "RUNTIME_SA=${RUNTIME_SA}"
