#!/usr/bin/env bash
set -euo pipefail

# Deploy Singapore Walk-Cycle-Ride Geospatial Demo to Cloud Run with a least-privilege SA
# Usage:
#   ./scripts/deploy_cloud_run.sh --project example-project-id [--service bq-sg-transport-demo] [--dataset sg_transport_demo] [--region asia-southeast1] [--app-only] [--dry-run]

PROJECT_ID="${GCP_PROJECT_ID:-}"
SERVICE="${CLOUD_RUN_SERVICE:-bq-sg-transport-demo}"
DATASET="${BQ_DATASET:-sg_transport_demo}"
REGION="${BQ_REGION:-asia-southeast1}"
VERTEX_LOCATION="${VERTEX_LOCATION:-global}"
GEMINI_MODEL="${GEMINI_MODEL:-gemini-2.5-flash}"
APP_ONLY=0
DRY_RUN=0
ALLOW_UNAUTH=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT_ID="$2"; shift 2 ;;
    --service) SERVICE="$2"; shift 2 ;;
    --dataset) DATASET="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --app-only) APP_ONLY=1; shift ;;
    --private) ALLOW_UNAUTH=0; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      sed -n '3,6p' "$0"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "$PROJECT_ID" ]]; then
  echo "Error: --project <PROJECT_ID> (or GCP_PROJECT_ID env var) is required." >&2
  exit 1
fi

SA_NAME="sg-transport-demo-runner"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

run_cmd() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[DRY-RUN] $*"
  else
    "$@"
  fi
}

echo "==> Deploy target: service=${SERVICE}, project=${PROJECT_ID}, region=${REGION}, dataset=${DATASET}"
echo "==> Runtime SA: ${SA_EMAIL} (app_only=${APP_ONLY}, allow_unauth=${ALLOW_UNAUTH})"

if [[ "$APP_ONLY" -eq 0 ]]; then
  echo "==> Ensuring least-privilege runtime service account and dataset-scoped IAM..."
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[DRY-RUN] Create SA ${SA_EMAIL} if missing; grant roles/bigquery.jobUser + roles/aiplatform.user; grant READER on ${PROJECT_ID}:${DATASET}"
  else
    gcloud iam service-accounts describe "${SA_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1 || \
      gcloud iam service-accounts create "${SA_NAME}" \
        --project="${PROJECT_ID}" \
        --display-name="SG Transport Geo Demo Runner" \
        --quiet

    gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
      --member="serviceAccount:${SA_EMAIL}" \
      --role="roles/bigquery.jobUser" \
      --condition=None \
      --quiet >/dev/null

    gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
      --member="serviceAccount:${SA_EMAIL}" \
      --role="roles/aiplatform.user" \
      --condition=None \
      --quiet >/dev/null

    # Dataset-scoped READER access (SA cannot read other datasets in the project)
    bq query --project_id="${PROJECT_ID}" --location="${REGION}" --use_legacy_sql=false <<SQL
GRANT \`roles/bigquery.dataViewer\`
ON SCHEMA \`${PROJECT_ID}.${DATASET}\`
TO "serviceAccount:${SA_EMAIL}";
SQL
  fi
fi

AUTH_FLAG="--no-allow-unauthenticated"
if [[ "$ALLOW_UNAUTH" -eq 1 ]]; then
  AUTH_FLAG="--allow-unauthenticated"
fi

if [[ "$APP_ONLY" -eq 1 ]]; then
  echo "==> Running collaborator-safe app-only redeploy (preserving live env/SA/IAM)..."
  run_cmd gcloud run deploy "${SERVICE}" \
    --source . \
    --project "${PROJECT_ID}" \
    --region "${REGION}" \
    --quiet
else
  echo "==> Building and deploying Cloud Run service..."
  run_cmd gcloud run deploy "${SERVICE}" \
    --source . \
    --project "${PROJECT_ID}" \
    --region "${REGION}" \
    --service-account "${SA_EMAIL}" \
    --memory 512Mi \
    --cpu 1 \
    --max-instances 3 \
    --set-env-vars "GCP_PROJECT_ID=${PROJECT_ID},BQ_DATASET=${DATASET},BQ_REGION=${REGION},VERTEX_LOCATION=${VERTEX_LOCATION},GEMINI_MODEL=${GEMINI_MODEL}" \
    ${AUTH_FLAG} \
    --quiet
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  URL=$(gcloud run services describe "${SERVICE}" --project "${PROJECT_ID}" --region "${REGION}" --format="value(status.url)" | tail -n 1)
  echo "==> Deployed URL: ${URL}"
fi
