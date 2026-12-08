#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

# Teardown Singapore Urban Mobility & Geospatial Demo (1:1 cleanup with provision.sh & deploy_cloud_run.sh)
# Usage:
#   ./scripts/teardown.sh --project example-project-id [--dataset sg_transport_demo] [--service bq-sg-transport-demo] [--region asia-southeast1] [--dry-run] [--yes]

PROJECT_ID="${GCP_PROJECT_ID:-}"
DATASET="${BQ_DATASET:-sg_transport_demo}"
SERVICE="${CLOUD_RUN_SERVICE:-bq-sg-transport-demo}"
REGION="${BQ_REGION:-asia-southeast1}"
DRY_RUN=0
AUTO_YES=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT_ID="$2"; shift 2 ;;
    --dataset) DATASET="$2"; shift 2 ;;
    --service) SERVICE="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --yes|-y) AUTO_YES=1; shift ;;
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

STAGE_US_BUCKET="${PROJECT_ID}-${DATASET//_/-}-stage-us"
BRONZE_SG_BUCKET="${PROJECT_ID}-${DATASET//_/-}-bronze"
SA_NAME="sg-transport-demo-runner"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

echo "==> Teardown plan for project=${PROJECT_ID}:"
echo "    - Cloud Run service (if deployed): ${SERVICE} (${REGION})"
echo "    - Runtime Service Account & IAM bindings (if created): ${SA_EMAIL}"
echo "    - BigQuery dataset (and all tables/views): ${PROJECT_ID}:${DATASET}"
echo "    - Bronze GCS bucket: gs://${BRONZE_SG_BUCKET}"
echo "    - Temp US staging GCS bucket (if left over): gs://${STAGE_US_BUCKET}"

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[DRY-RUN] No resources deleted."
  exit 0
fi

if [[ "$AUTO_YES" -ne 1 ]]; then
  read -r -p "Proceed with deleting these resources? [y/N] " reply
  [[ "$reply" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 0; }
fi

# 0. Delete Cloud Run service and least-privilege runtime SA (if deployed)
if gcloud run services describe "${SERVICE}" --project="${PROJECT_ID}" --region="${REGION}" >/dev/null 2>&1; then
  gcloud run services delete "${SERVICE}" --project="${PROJECT_ID}" --region="${REGION}" --quiet
  echo "Deleted Cloud Run service ${SERVICE}"
else
  echo "Cloud Run service ${SERVICE} already absent."
fi

if gcloud iam service-accounts describe "${SA_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  for role in roles/bigquery.jobUser roles/aiplatform.user; do
    gcloud projects remove-iam-policy-binding "${PROJECT_ID}" \
      --member="serviceAccount:${SA_EMAIL}" \
      --role="${role}" \
      --quiet >/dev/null 2>&1 || true
  done
  gcloud iam service-accounts delete "${SA_EMAIL}" --project="${PROJECT_ID}" --quiet
  echo "Deleted runtime SA ${SA_EMAIL}"
else
  echo "Runtime SA ${SA_EMAIL} already absent."
fi

# 1. Delete BigQuery dataset (ignore Not found only)
if bq show --project_id="${PROJECT_ID}" "${PROJECT_ID}:${DATASET}" >/dev/null 2>&1; then
  bq rm -r -f -d "${PROJECT_ID}:${DATASET}"
  echo "Deleted BigQuery dataset ${PROJECT_ID}:${DATASET}"
else
  echo "BigQuery dataset ${PROJECT_ID}:${DATASET} already absent."
fi

# 2. Delete Bronze and any leftover US staging GCS buckets (verify projectNumber ownership first; fail closed)
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)' | tail -n 1 | tr -d '[:space:]')"
if [[ -z "$PROJECT_NUMBER" ]]; then
  echo "Error: Unable to resolve projectNumber for project '${PROJECT_ID}'." >&2
  exit 1
fi

for b in "${BRONZE_SG_BUCKET}" "${STAGE_US_BUCKET}"; do
  if gcloud storage buckets describe "gs://${b}" --format='value(projectNumber)' >/dev/null 2>&1; then
    BUCKET_PROJECT_NUMBER="$(gcloud storage buckets describe "gs://${b}" --format='value(projectNumber)' | tail -n 1 | tr -d '[:space:]')"
    if [[ "$BUCKET_PROJECT_NUMBER" != "$PROJECT_NUMBER" ]]; then
      echo "Error: Bucket gs://${b} is owned by projectNumber ${BUCKET_PROJECT_NUMBER}, not ${PROJECT_ID} (${PROJECT_NUMBER}). Refusing to delete." >&2
      exit 1
    fi
    gcloud storage rm -r "gs://${b}" --quiet
    echo "Deleted GCS bucket gs://${b}"
  else
    echo "GCS bucket gs://${b} already absent (or inaccessible)."
  fi
done

echo "==> Teardown complete."
