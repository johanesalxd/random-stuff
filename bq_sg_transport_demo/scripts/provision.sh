#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

# Provision Singapore Urban Mobility & Geospatial Demo (Overture Maps -> BigQuery asia-southeast1)
# Usage:
#   ./scripts/provision.sh --project example-project-id [--dataset sg_transport_demo] [--region asia-southeast1] [--dry-run]

PROJECT_ID="${GCP_PROJECT_ID:-}"
DATASET="${BQ_DATASET:-sg_transport_demo}"
REGION="${BQ_REGION:-asia-southeast1}"
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT_ID="$2"; shift 2 ;;
    --dataset) DATASET="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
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

STAGE_US_BUCKET="${PROJECT_ID}-${DATASET//_/-}-stage-us"
BRONZE_SG_BUCKET="${PROJECT_ID}-${DATASET//_/-}-bronze"

run_cmd() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[DRY-RUN] $*"
  else
    "$@"
  fi
}

echo "==> Target: project=${PROJECT_ID}, dataset=${DATASET}, region=${REGION}"
echo "==> Buckets: bronze=gs://${BRONZE_SG_BUCKET} (${REGION}), temp_export=gs://${STAGE_US_BUCKET} (US)"

# 1. Create regional Bronze GCS bucket (asia-southeast1) + temporary US export bucket (for Overture Maps US -> SG copy)
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[DRY-RUN] Verify projectNumber ownership if gs://${STAGE_US_BUCKET} / gs://${BRONZE_SG_BUCKET} exist, else create in ${PROJECT_ID}"
else
  PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)' | tail -n 1 | tr -d '[:space:]')"
  if [[ -z "$PROJECT_NUMBER" ]]; then
    echo "Error: Unable to resolve projectNumber for project '${PROJECT_ID}'." >&2
    exit 1
  fi

  ensure_owned_bucket() {
    local bucket="$1"
    local location="$2"
    if gcloud storage buckets describe "gs://${bucket}" --format='value(projectNumber)' >/dev/null 2>&1; then
      local bucket_proj_num
      bucket_proj_num="$(gcloud storage buckets describe "gs://${bucket}" --format='value(projectNumber)' | tail -n 1 | tr -d '[:space:]')"
      if [[ "$bucket_proj_num" != "$PROJECT_NUMBER" ]]; then
        echo "Error: Bucket gs://${bucket} is owned by projectNumber ${bucket_proj_num}, not ${PROJECT_ID} (${PROJECT_NUMBER}). Aborting." >&2
        exit 1
      fi
    else
      gcloud storage buckets create "gs://${bucket}" --project="${PROJECT_ID}" --location="${location}" --uniform-bucket-level-access --quiet
    fi
  }

  ensure_owned_bucket "${STAGE_US_BUCKET}" "US"
  ensure_owned_bucket "${BRONZE_SG_BUCKET}" "${REGION}"
fi

# 2. Export curated Singapore slice from public Overture Maps (US) to Parquet in US staging bucket
EXPORT_ROADS_SQL="EXPORT DATA OPTIONS(
  uri='gs://${STAGE_US_BUCKET}/overture_sg/roads_rail_*.parquet',
  format='PARQUET',
  overwrite=true
) AS
SELECT
  id,
  subtype,
  class,
  COALESCE(names.primary, CONCAT(INITCAP(subtype), ' (', COALESCE(class, 'unclassified'), ')')) AS route_name,
  ROUND(ST_LENGTH(geometry) / 1000, 3) AS length_km,
  ST_ASGEOJSON(geometry) AS geojson,
  CASE
    WHEN bbox.xmax < 103.76 THEN 'West'
    WHEN bbox.ymin > 1.38 THEN 'North'
    WHEN bbox.xmin > 103.88 THEN 'East'
    ELSE 'Central'
  END AS corridor_zone
FROM \`bigquery-public-data.overture_maps.segment\`
WHERE bbox.xmin BETWEEN 103.60 AND 104.05
  AND bbox.ymin BETWEEN 1.22 AND 1.48
  AND ((subtype = 'road' AND class IN ('motorway', 'trunk', 'primary')) OR subtype = 'rail');"

EXPORT_PLACES_SQL="EXPORT DATA OPTIONS(
  uri='gs://${STAGE_US_BUCKET}/overture_sg/places_*.parquet',
  format='PARQUET',
  overwrite=true
) AS
SELECT
  id,
  names.primary AS place_name,
  COALESCE(basic_category, 'other') AS basic_category,
  ROUND(COALESCE(confidence, 0.0), 3) AS confidence,
  ST_ASGEOJSON(geometry) AS geojson,
  CASE
    WHEN bbox.xmax < 103.76 THEN 'West'
    WHEN bbox.ymin > 1.38 THEN 'North'
    WHEN bbox.xmin > 103.88 THEN 'East'
    ELSE 'Central'
  END AS corridor_zone
FROM \`bigquery-public-data.overture_maps.place\`
WHERE bbox.xmin BETWEEN 103.60 AND 104.05
  AND bbox.ymin BETWEEN 1.22 AND 1.48
  AND names.primary IS NOT NULL;"

echo "==> Exporting Singapore Overture Maps slices to Parquet (US)..."
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[DRY-RUN] bq query (US) EXPORT roads_rail + places to gs://${STAGE_US_BUCKET}/overture_sg/"
else
  printf '%s\n' "$EXPORT_ROADS_SQL" | bq query --project_id="${PROJECT_ID}" --location=US --use_legacy_sql=false --nouse_cache
  printf '%s\n' "$EXPORT_PLACES_SQL" | bq query --project_id="${PROJECT_ID}" --location=US --use_legacy_sql=false --nouse_cache
fi

# 3. Copy Parquet files into regional Bronze bucket (asia-southeast1) and remove temporary US bucket
echo "==> Transferring Parquet files to regional Bronze bucket (${REGION})..."
run_cmd gcloud storage cp "gs://${STAGE_US_BUCKET}/overture_sg/*.parquet" "gs://${BRONZE_SG_BUCKET}/overture_sg/" --quiet
run_cmd gcloud storage rm -r "gs://${STAGE_US_BUCKET}" --quiet

# 4. Create Singapore BigQuery dataset and materialize clustered native GEOGRAPHY tables + governed views
MATERIALIZE_SQL="CREATE SCHEMA IF NOT EXISTS \`${PROJECT_ID}.${DATASET}\`
OPTIONS (
  location = '${REGION}',
  description = 'Singapore Urban Mobility & Geospatial Analytics Demo (Walk-Cycle-Ride) sourced from public Overture Maps, resident in ${REGION}.'
);

LOAD DATA OVERWRITE \`${PROJECT_ID}.${DATASET}._stg_roads_rail\`
FROM FILES (
  format = 'PARQUET',
  uris = ['gs://${BRONZE_SG_BUCKET}/overture_sg/roads_rail_*.parquet']
);

LOAD DATA OVERWRITE \`${PROJECT_ID}.${DATASET}._stg_places\`
FROM FILES (
  format = 'PARQUET',
  uris = ['gs://${BRONZE_SG_BUCKET}/overture_sg/places_*.parquet']
);

CREATE OR REPLACE TABLE \`${PROJECT_ID}.${DATASET}.sg_roads_rail\` (
  id STRING OPTIONS(description='Overture Maps segment identifier'),
  subtype STRING OPTIONS(description='Transport mode: road or rail'),
  class STRING OPTIONS(description='Road or rail classification (motorway, trunk, primary, subway, rail, etc.)'),
  route_name STRING OPTIONS(description='Primary named expressway, arterial road, or rail corridor'),
  corridor_zone STRING OPTIONS(description='Geographic planning zone in Singapore: West, North, Central, or East'),
  length_km FLOAT64 OPTIONS(description='Geodesic segment length in kilometers computed via ST_LENGTH'),
  geometry GEOGRAPHY OPTIONS(description='WGS84 LineString/MultiLineString geometry clustered for spatial pruning')
)
CLUSTER BY geometry
OPTIONS (
  description = 'Singapore expressways, major arterials, and rail corridors from public Overture Maps, clustered on WGS84 GEOGRAPHY.'
) AS
SELECT
  id,
  subtype,
  class,
  route_name,
  corridor_zone,
  length_km,
  ST_GEOGFROMGEOJSON(geojson, make_valid => TRUE) AS geometry
FROM \`${PROJECT_ID}.${DATASET}._stg_roads_rail\`
WHERE geojson IS NOT NULL;

CREATE OR REPLACE TABLE \`${PROJECT_ID}.${DATASET}.sg_places\` (
  id STRING OPTIONS(description='Overture Maps place identifier'),
  place_name STRING OPTIONS(description='Primary place or amenity name'),
  basic_category STRING OPTIONS(description='Standardized Overture place category (e.g., restaurant, school, hospital, park)'),
  confidence FLOAT64 OPTIONS(description='Overture Maps place existence confidence score (0.0 to 1.0)'),
  corridor_zone STRING OPTIONS(description='Geographic planning zone in Singapore: West, North, Central, or East'),
  s2_cell_13 INT64 OPTIONS(description='Precomputed S2 Level-13 cell ID (~1.27 km2) for privacy-safe grid aggregation'),
  geometry GEOGRAPHY OPTIONS(description='WGS84 Point geometry clustered for spatial pruning')
)
CLUSTER BY geometry
OPTIONS (
  description = 'Singapore points of interest and daily-living amenities from public Overture Maps, clustered on WGS84 GEOGRAPHY.'
) AS
SELECT
  id,
  place_name,
  basic_category,
  confidence,
  corridor_zone,
  S2_CELLIDFROMPOINT(ST_GEOGFROMGEOJSON(geojson, make_valid => TRUE), level => 13) AS s2_cell_13,
  ST_GEOGFROMGEOJSON(geojson, make_valid => TRUE) AS geometry
FROM \`${PROJECT_ID}.${DATASET}._stg_places\`
WHERE geojson IS NOT NULL;

CREATE OR REPLACE TABLE \`${PROJECT_ID}.${DATASET}.sg_transit_hubs\` (
  hub_name STRING OPTIONS(description='Major Singapore MRT / multimodal transit hub name'),
  corridor_zone STRING OPTIONS(description='Geographic planning zone: West, North, Central, or East'),
  hub_tier STRING OPTIONS(description='Urban planning role: Regional Centre, Industrial Gateway, Maritime Gateway, Business Park Hub, or CBD Core'),
  geometry GEOGRAPHY OPTIONS(description='WGS84 Point location of the transit hub')
)
CLUSTER BY geometry
OPTIONS (
  description = 'Reference table of 10 major Singapore MRT and multimodal transport hubs for Walk-Cycle-Ride catchment analysis.'
) AS
SELECT hub_name, corridor_zone, hub_tier, ST_GEOGPOINT(lon, lat) AS geometry
FROM UNNEST([
  STRUCT('Jurong East MRT' AS hub_name, 'West' AS corridor_zone, 'Regional Centre' AS hub_tier, 103.7422 AS lon, 1.3329 AS lat),
  STRUCT('Tuas Link MRT', 'West', 'Industrial Gateway', 103.6369, 1.3404),
  STRUCT('Woodlands MRT', 'North', 'Regional Centre', 103.7865, 1.4369),
  STRUCT('Raffles Place MRT', 'Central', 'CBD Core', 103.8515, 1.2839),
  STRUCT('Orchard MRT', 'Central', 'CBD Core', 103.8322, 1.3040),
  STRUCT('Marina Bay MRT', 'Central', 'CBD Core', 103.8546, 1.2764),
  STRUCT('HarbourFront MRT', 'Central', 'Maritime Gateway', 103.8214, 1.2654),
  STRUCT('Paya Lebar MRT', 'East', 'Regional Centre', 103.8925, 1.3181),
  STRUCT('Tampines MRT', 'East', 'Regional Centre', 103.9454, 1.3533),
  STRUCT('Expo MRT', 'East', 'Business Park Hub', 103.9615, 1.3354)
]);

-- Privacy-safe S2 grid density view (minimum-count suppression k >= 10; zero raw POI coordinates)
CREATE OR REPLACE VIEW \`${PROJECT_ID}.${DATASET}.v_sg_s2_density_k10\`
OPTIONS (
  description = 'Privacy-safe server-side S2 Level-13 amenity density cells across Singapore (minimum-count suppression k >= 10 enforced with synthetic cell polygons).'
) AS
SELECT
  s2_cell_13,
  ANY_VALUE(corridor_zone) AS corridor_zone,
  COUNT(*) AS poi_density,
  COUNT(DISTINCT basic_category) AS category_diversity,
  ST_BUFFER(ST_GEOGPOINT(ROUND(AVG(ST_X(geometry)), 3), ROUND(AVG(ST_Y(geometry)), 3)), 520, 2) AS cell_hull,
  ST_GEOGPOINT(ROUND(AVG(ST_X(geometry)), 3), ROUND(AVG(ST_Y(geometry)), 3)) AS cell_centroid
FROM \`${PROJECT_ID}.${DATASET}.sg_places\`
GROUP BY s2_cell_13
HAVING COUNT(*) >= 10;

-- Pre-joined 500m hub catchment summary view (used by BI dashboards & Data Agents)
CREATE OR REPLACE VIEW \`${PROJECT_ID}.${DATASET}.v_sg_hub_catchment_500m\`
OPTIONS (
  description = 'Walk-Cycle-Ride 500m walking catchment KPIs per Singapore transit hub (amenity density, diversity, and average walk distance).'
) AS
SELECT
  h.hub_name,
  h.corridor_zone,
  h.hub_tier,
  COUNT(p.id) AS amenities_within_500m,
  COUNT(DISTINCT p.basic_category) AS distinct_categories,
  ROUND(AVG(ST_DISTANCE(p.geometry, h.geometry)), 1) AS avg_distance_m,
  ANY_VALUE(h.geometry) AS hub_geometry,
  ST_BUFFER(ANY_VALUE(h.geometry), 500) AS catchment_ring_500m
FROM \`${PROJECT_ID}.${DATASET}.sg_transit_hubs\` h
LEFT JOIN \`${PROJECT_ID}.${DATASET}.sg_places\` p
  ON ST_DWITHIN(p.geometry, h.geometry, 500)
GROUP BY h.hub_name, h.corridor_zone, h.hub_tier;

DROP TABLE IF EXISTS \`${PROJECT_ID}.${DATASET}._stg_roads_rail\`;
DROP TABLE IF EXISTS \`${PROJECT_ID}.${DATASET}._stg_places\`;"

echo "==> Materializing clustered GEOGRAPHY tables and governed views in ${REGION}..."
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[DRY-RUN] bq query (${REGION}) LOAD Parquet -> sg_roads_rail, sg_places, sg_transit_hubs, v_sg_s2_density_k10, v_sg_hub_catchment_500m"
else
  printf '%s\n' "$MATERIALIZE_SQL" | bq query --project_id="${PROJECT_ID}" --location="${REGION}" --use_legacy_sql=false --nouse_cache
  echo "==> Verifying materialized table row counts & storage..."
  bq query --project_id="${PROJECT_ID}" --location="${REGION}" --use_legacy_sql=false <<SQL
SELECT table_id, row_count, ROUND(size_bytes / 1024 / 1024, 2) AS size_mb
FROM \`${PROJECT_ID}.${DATASET}.__TABLES__\`
ORDER BY table_id;
SQL
fi

echo "==> Done! Provisioned ${PROJECT_ID}.${DATASET} (${REGION}) + Bronze Parquet gs://${BRONZE_SG_BUCKET}/overture_sg/"
