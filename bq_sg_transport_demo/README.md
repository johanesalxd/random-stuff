# Singapore Walk-Cycle-Ride · BigQuery Geospatial Live Demo

An end-to-end, lightweight geospatial analytics web application demonstrating how **BigQuery Geospatial**, **server-side S2 privacy grid aggregation**, **basemap-agnostic `MapLibre` + `deck.gl` rendering**, and a **Gemini natural-language spatial SQL agent** work together on real Singapore mobility data in `asia-southeast1`.

## What This Dataset Is About

All data is sourced from the public **Overture Maps Foundation** BigQuery dataset (`bigquery-public-data.overture_maps`, WGS84 / EPSG:4326), sliced cleanly to Singapore's bounding box (`103.60°E–104.05°E`, `1.22°N–1.48°N`) using a two-tier Bronze-to-Gold architecture:

1. **Bronze (Open Archive in Cloud Storage):** Exported Parquet files stored in `gs://<project>-sg-transport-demo-bronze/overture_sg/` (`asia-southeast1`).
2. **Gold (BigQuery Native `GEOGRAPHY`, `CLUSTER BY geometry`):** Curated spatial tables and governed views in `<project>.sg_transport_demo` (`asia-southeast1`):

| Object | Type | Clustered By | Purpose |
| :--- | :--- | :--- | :--- |
| `sg_roads_rail` | Table | `geometry` | Singapore expressways (`motorway`, `trunk`), primary arterials, and rail corridors with precomputed geodesic `length_km` (`ST_LENGTH`). |
| `sg_places` | Table | `geometry` | Singapore points of interest and daily-living amenities with precomputed `s2_cell_13` (`S2_CELLIDFROMPOINT`) for privacy-safe grid rollups. |
| `sg_transit_hubs` | Table | `geometry` | 10 major Singapore MRT and multimodal hubs (Jurong East, Tuas Link, Woodlands, Raffles Place, Orchard, Marina Bay, HarbourFront, Paya Lebar, Tampines, Expo). |
| `v_sg_s2_density_k10` | View | Virtual | Server-side S2 Level-13 (~1.27 km²) density cells enforcing a `k >= 10` privacy floor so raw coordinates never leave BigQuery. |
| `v_sg_hub_catchment_500m` | View | Virtual | Pre-joined 500m Walk-Cycle-Ride catchment KPIs (`ST_DWITHIN`, `ST_BUFFER`, `ST_DISTANCE`) across all 10 hubs. |

## Two-Tab Web Experience

1. **Overview & Architecture Tab (`?tab=overview`):** Single-page visual briefing showing the 5-layer Singapore architecture diagram (Bronze Parquet → Clustered BigQuery `GEOGRAPHY` Gold → Governed S2/Catchment Views → Cloud Run + Gemini → `MapLibre`/`deck.gl`), live `INFORMATION_SCHEMA` dataset inventory, security/cost guardrails, and 1-click **Launch Act 1–4** buttons.
2. **Live Interactive Map Tab (default):** Full-bleed `MapLibre` + `deck.gl` Singapore map paired with the 4-Act *"Walk-Cycle-Ride"* storyline and a collapsible **Live SQL & Telemetry X-Ray** drawer (**Copy SQL** button for BigQuery Studio / Geo Viz).

## 4-Act Storyline ("Walk-Cycle-Ride" Hub Accessibility)

1. **Act 1 — Transport Backbone (`ST_LENGTH`):** Inspect Singapore's expressway and rail spine queried live from `CLUSTER BY geometry` tables.
2. **Act 2 — First/Last-Mile Hub Catchment (`ST_DWITHIN`, `ST_BUFFER`, `ST_DISTANCE`):** Interactively explore 250m–1,200m walking catchments around any of the 10 Singapore hubs and compare amenity diversity vs. underserved corridors.
3. **Act 3 — Privacy-Safe S2 Density Heatmap (`S2_CELLIDFROMPOINT`):** Aggregate raw points server-side into k-thresholded S2 cells with a zone scope selector (simulating agency Row-Level Security) rendered as 3D `deck.gl` polygons.
4. **Act 4 — Ask the Transport Map (Gemini + Fail-Closed SQL Gate):** Ask plain-English mobility questions; Gemini generates read-only spatial SQL validated via strict single-`SELECT` dataset allowlist + BigQuery `dry_run` (`<= 100 MB`), executes live, and plots returned GeoJSON features onto the map.

Every act includes a collapsible **Live SQL & Telemetry X-Ray** drawer showing exact BigQuery SQL, bytes scanned, latency, and a **Copy SQL** button to paste directly into **BigQuery Studio** or **BigQuery Geo Viz**.

## Quick Start

### 1. Provision Singapore Dataset (`asia-southeast1`)

```bash
# Preview actions without creating cloud resources
./scripts/provision.sh --project example-project-id --dry-run

# Materialize Bronze Parquet + Gold BigQuery GEOGRAPHY tables in asia-southeast1
./scripts/provision.sh --project example-project-id --dataset sg_transport_demo --region asia-southeast1
```

### 2. Run Locally with `uv`

```bash
cp .env.example .env
# Edit .env and set GCP_PROJECT_ID=example-project-id

uv run uvicorn app.main:app --reload --port 8080
```

Open `http://localhost:8080` in your browser.

### 3. Optional Cloud Run Deployment (Least-Privilege SA)

```bash
# Preview Cloud Run deployment plan
./scripts/deploy_cloud_run.sh --project example-project-id --dry-run

# First-time deploy (provisions dataset-scoped runtime SA + Cloud Run service)
./scripts/deploy_cloud_run.sh --project example-project-id --region asia-southeast1

# Routine code-only redeploy (preserves live SA, env vars, and IAM)
./scripts/deploy_cloud_run.sh --project example-project-id --region asia-southeast1 --app-only
```

### 4. Full 1:1 Teardown

```bash
# Preview resources to delete
./scripts/teardown.sh --project example-project-id --dry-run

# Delete BigQuery dataset and regional Bronze GCS bucket
./scripts/teardown.sh --project example-project-id --yes
```
