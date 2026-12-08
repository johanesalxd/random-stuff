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
| `v_sg_s2_density_k10` | View | Virtual | Server-side S2 Level-13 (~1.27 km²) density cells enforcing minimum-count suppression (`k >= 10`) with synthetic cell polygons (zero raw POI coordinates). |
| `v_sg_hub_catchment_500m` | View | Virtual | Pre-joined 500m Walk-Cycle-Ride catchment KPIs (`ST_DWITHIN`, `ST_BUFFER`, `ST_DISTANCE`) across all 10 hubs. |

## Two-Tab Web Experience

1. **Overview & Architecture Tab (`?tab=overview`):** Single-page visual briefing showing the 5-layer Singapore architecture diagram (Bronze Parquet → Clustered BigQuery `GEOGRAPHY` Gold → Governed S2/Catchment Views → Cloud Run + Gemini → `MapLibre`/`deck.gl`), live `INFORMATION_SCHEMA` dataset inventory, security/cost guardrails, and 1-click **Launch Act 1–4** buttons.
2. **Live Interactive Map Tab (default):** Full-bleed `MapLibre` + `deck.gl` Singapore map paired with the 4-Act *"Walk-Cycle-Ride"* storyline and a collapsible **Live SQL & Telemetry X-Ray** drawer (**Copy SQL** button for BigQuery Studio / Geo Viz).

## 4-Act Storyline ("Walk-Cycle-Ride" Hub Accessibility)

1. **Act 1 — Transport Backbone (`ST_LENGTH`):** Inspect Singapore's expressway and rail spine queried live from `CLUSTER BY geometry` tables.
2. **Act 2 — First/Last-Mile Hub Catchment (`ST_DWITHIN`, `ST_BUFFER`, `ST_DISTANCE`):** Interactively explore 250m–1,200m walking catchments around any of the 10 Singapore hubs and compare amenity diversity vs. underserved corridors.
3. **Act 3 — Privacy-Safe S2 Density Heatmap (`S2_CELLIDFROMPOINT`):** Aggregate points server-side into minimum-count suppressed (`k >= 10`) synthetic S2 cell polygons (zero raw POI coordinates) with a zone scope selector (simulating agency Row-Level Security) rendered as 3D `deck.gl` polygons.
4. **Act 4 — Ask the Transport Map (Gemini + Fail-Closed SQL Gate):** Ask plain-English mobility questions; Gemini generates read-only spatial SQL validated via pre-flight single-`SELECT` checks, an authoritative BigQuery `dry_run` gate (`statement_type == "SELECT"`, every `referenced_tables` entry inside the demo dataset, `<= 100 MB` scan cap), 15s job timeout, and 500-row cap, then executes live and plots returned GeoJSON features onto the map.

Every act includes a collapsible **Live SQL & Telemetry X-Ray** drawer showing exact BigQuery SQL, bytes scanned, latency, and a **Copy SQL** button to paste directly into **BigQuery Studio** or **BigQuery Geo Viz**.

## Quick Start

### Prerequisites & Cost Guardrails

- **Required Google Cloud APIs:** Enable `bigquery.googleapis.com`, `storage.googleapis.com`, `aiplatform.googleapis.com`, `run.googleapis.com`, and `cloudbuild.googleapis.com` in your target project.
- **Cost Controls:** `provision.sh` exports only the Singapore bounding box (`103.60°E–104.05°E`, `1.22°N–1.48°N`) once. The FastAPI backend enforces `MAX_BYTES_BILLED` (`100 MB` default), a `15s` BigQuery query timeout and `500`-row cap on `/api/ask`, per-IP sliding-window rate limits (`30 req/min` on `/api/ask`, `120 req/min` on `/api/overview` & `/api/act/*`), and Cloud Run `--max-instances 3` (Vertex AI Gemini usage is billed per token).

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

> **Local Least-Privilege Tip:** To test locally with the same dataset-scoped permissions as Cloud Run instead of broad personal credentials, impersonate the runtime service account via `gcloud auth application-default login --impersonate-service-account=sg-transport-demo-runner@example-project-id.iam.gserviceaccount.com`.

### 3. Optional Cloud Run Deployment (Private by Default, Least-Privilege SA)

`deploy_cloud_run.sh` deploys **private (IAM-authenticated) by default** (`--no-allow-unauthenticated`). You can enable Direct Cloud Run IAP (`--iap`) or explicitly opt into public access (`--public` / `--allow-unauthenticated`).

```bash
# Preview Cloud Run deployment plan
./scripts/deploy_cloud_run.sh --project example-project-id --dry-run

# First-time private deploy (provisions dataset-scoped runtime SA + IAM-protected Cloud Run service)
./scripts/deploy_cloud_run.sh --project example-project-id --region asia-southeast1

# Connect to the private service locally
gcloud run services proxy bq-sg-transport-demo --project=example-project-id --region=asia-southeast1

# Optional: enable Direct Cloud Run IAP (grant roles/iap.httpsResourceAccessor to authorized users)
./scripts/deploy_cloud_run.sh --project example-project-id --region asia-southeast1 --iap

# Optional: explicit public opt-in (demo / sandbox environments only)
./scripts/deploy_cloud_run.sh --project example-project-id --region asia-southeast1 --public

# Routine code-only redeploy (requires existing service; preserves live SA, env vars, and IAM)
./scripts/deploy_cloud_run.sh --project example-project-id --region asia-southeast1 --app-only
```

### 4. Full 1:1 Teardown

```bash
# Preview resources to delete
./scripts/teardown.sh --project example-project-id --dry-run

# Delete BigQuery dataset, regional Bronze GCS bucket, Cloud Run service, and runtime SA
./scripts/teardown.sh --project example-project-id --yes
```

## Two-Surface Hosting (GitHub Pages Snapshot + Live Cloud Run)

A single `web/index.html` powers both surfaces automatically with no mode-toggle UI:

1. **Zero-Auth GitHub Pages Snapshot (`.../bq_sg_transport_demo/web/`):** On static hosts like `*.github.io` or `?mode=snapshot`, it makes zero `/api/*` requests and loads `web/snapshot/sg_snapshot.json` directly (`Interactive Snapshot · $0` pill); on other hosts it probes `/api/health` once and falls back to snapshot if unavailable. For local static testing, run `python3 -m http.server 8000 -d web` and open `http://localhost:8000`. Acts 1–3 remain fully interactive (mode filters, hub/radius sliders, S2 zone/k-threshold controls), and Act 4 replays the four preset prompts (free-form questions note that live BigQuery + Gemini mode is required).
2. **Live IAP Cloud Run (with `?mode=snapshot` Fallback):** When `/api/health` returns `ok` with a configured project, the frontend queries BigQuery and Vertex AI Gemini live (`Live · asia-southeast1`). Append `?mode=snapshot` as an emergency fallback to force snapshot mode, or let the client fall back automatically on `401`/`403`/non-JSON IAP redirects.

To refresh and validate the static snapshot against a provisioned project (`--validate` checks `GCP_PROJECT_ID` from `.env`, environment, or `--project` to prevent project-ID leaks):

```bash
uv run python scripts/export_canned_snapshot.py --out web/snapshot/sg_snapshot.json
/usr/bin/python3 -IB scripts/export_canned_snapshot.py --validate web/snapshot/sg_snapshot.json
```

> **Optional External Load Balancer (Customer-Owned Orgs):** For custom corporate domains or centralized Cloud Armor WAF policies in customer-owned GCP organizations, place a Global External Application Load Balancer in front of the Cloud Run serverless NEG with IAP enabled at the backend service (no code changes required; keep `X-Forwarded-For` rightmost-IP handling aligned with your proxy hops).

## Data Attribution & Licensing

- **Overture Maps Foundation:** Underlying road, rail, and place geometries are sourced from `bigquery-public-data.overture_maps` (Overture Maps Foundation). Overture Places and Transportation themes incorporate OpenStreetMap data licensed under the **Open Database License (ODbL)** alongside Overture-curated data; retain appropriate Overture Maps / OpenStreetMap (`© OpenStreetMap contributors`) attribution when redistributing derived outputs.
- **Basemap Tiles:** Interactive vector basemap tiles are rendered client-side via MapLibre GL + deck.gl (`Carto Positron` style by default).
- **Demo Security & Privacy Scope Notes:** In-memory rate limits (`30 req/min` on `/api/ask`, `120 req/min` on `/api/act/*`) apply per Cloud Run instance (up to `3x` at `--max-instances 3`) and assume direct Cloud Run ingress (`X-Forwarded-For` rightmost entry; adjust behind a custom HTTP(S) load balancer). Act 3's `k >= 10` minimum-count suppression with synthetic rounded-centroid polygons prevents raw point coordinates from leaving BigQuery, though it is a threshold filter rather than formal differential privacy against cross-filter differencing.
