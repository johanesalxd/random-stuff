"""FastAPI backend for the Singapore Walk-Cycle-Ride BigQuery Geospatial Demo."""

from __future__ import annotations

from collections import deque
import json
import logging
import os
import pathlib
import re
import threading
import time
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from google import genai
from google.api_core.exceptions import GoogleAPIError
from google.cloud import bigquery
from google.genai import types
from pydantic import BaseModel, Field

load_dotenv()

logger = logging.getLogger(__name__)

PROJECT_ID = os.getenv("GCP_PROJECT_ID", "").strip()
DATASET = os.getenv("BQ_DATASET", "sg_transport_demo").strip()
BQ_REGION = os.getenv("BQ_REGION", "asia-southeast1").strip()
VERTEX_LOCATION = os.getenv("VERTEX_LOCATION", "global").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
MAX_BYTES_BILLED = int(os.getenv("MAX_BYTES_BILLED", str(100 * 1024 * 1024)))
MAX_AGENT_DRY_RUN_BYTES = int(os.getenv("MAX_AGENT_DRY_RUN_BYTES", str(MAX_BYTES_BILLED)))

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
WEB_INDEX = BASE_DIR / "web" / "index.html"

app = FastAPI(
    title="Singapore Walk-Cycle-Ride · BigQuery Geospatial Demo",
    version="0.1.0",
)

_bq_client: bigquery.Client | None = None
_genai_client: genai.Client | None = None
_rate_limit_lock = threading.Lock()
_ask_hits: dict[str, deque[float]] = {}
_act_hits: dict[str, deque[float]] = {}
ASK_RATE_LIMIT_PER_MIN = int(os.getenv("ASK_RATE_LIMIT_PER_MIN", "30"))
ACT_RATE_LIMIT_PER_MIN = int(os.getenv("ACT_RATE_LIMIT_PER_MIN", "120"))
RATE_LIMIT_MAX_KEYS = 2048


def get_client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        rightmost = xff.split(",")[-1].strip()
        if rightmost:
            return rightmost
    return request.client.host if request.client else "unknown"


def check_rate_limit(
    hits: dict[str, deque[float]],
    client_ip: str,
    limit: int,
    endpoint_label: str,
) -> None:
    now = time.monotonic()
    with _rate_limit_lock:
        stale_keys = []
        for ip, q in hits.items():
            while q and now - q[0] > 60.0:
                q.popleft()
            if not q:
                stale_keys.append(ip)
        for ip in stale_keys:
            del hits[ip]

        q = hits.get(client_ip)
        if q is not None and len(q) >= limit:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded for {endpoint_label}. Please wait a minute and retry.",
            )

        if q is None:
            while len(hits) >= RATE_LIMIT_MAX_KEYS:
                oldest_ip = next(iter(hits))
                del hits[oldest_ip]
            q = deque()
            hits[client_ip] = q
        q.append(now)


def check_ask_rate_limit(client_ip: str) -> None:
    check_rate_limit(_ask_hits, client_ip, ASK_RATE_LIMIT_PER_MIN, "/api/ask")


def check_act_rate_limit(request: Request) -> None:
    check_rate_limit(_act_hits, get_client_ip(request), ACT_RATE_LIMIT_PER_MIN, "/api/act")


def get_bq() -> bigquery.Client:
    global _bq_client
    if not PROJECT_ID:
        raise HTTPException(
            status_code=500,
            detail="GCP_PROJECT_ID is not configured. Set GCP_PROJECT_ID in .env or environment.",
        )
    if _bq_client is None:
        _bq_client = bigquery.Client(project=PROJECT_ID, location=BQ_REGION)
    return _bq_client


def get_genai() -> genai.Client:
    global _genai_client
    if not PROJECT_ID:
        raise HTTPException(status_code=500, detail="GCP_PROJECT_ID is not configured.")
    if _genai_client is None:
        _genai_client = genai.Client(
            vertexai=True,
            project=PROJECT_ID,
            location=VERTEX_LOCATION,
        )
    return _genai_client


def fq(table: str) -> str:
    return f"`{PROJECT_ID}.{DATASET}.{table}`"


def run_bq_query(
    sql: str,
    params: list[bigquery.ScalarQueryParameter] | None = None,
    *,
    max_bytes: int | None = None,
    job_timeout_ms: int | None = None,
    max_results: int | None = None,
    result_timeout: float | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    client = get_bq()
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=max_bytes if max_bytes is not None else MAX_BYTES_BILLED,
        query_parameters=params or [],
        job_timeout_ms=job_timeout_ms,
    )
    t0 = time.perf_counter()
    job = None
    try:
        job = client.query(sql, job_config=job_config, location=BQ_REGION)
        result_kwargs: dict[str, Any] = {}
        if max_results is not None:
            result_kwargs["max_results"] = max_results
        if result_timeout is not None:
            result_kwargs["timeout"] = result_timeout
        rows = [dict(row.items()) for row in job.result(**result_kwargs)]
    except TimeoutError as exc:
        if job is not None:
            try:
                job.cancel()
            except Exception:
                logger.exception("Failed to cancel timed-out BigQuery job")
        logger.exception("BigQuery query timed out")
        raise HTTPException(
            status_code=504,
            detail="BigQuery query timed out before completing.",
        ) from exc
    except GoogleAPIError as exc:
        logger.exception("BigQuery query execution failed")
        raise HTTPException(
            status_code=502,
            detail="BigQuery query failed. Please retry.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Unexpected error during BigQuery query")
        raise HTTPException(
            status_code=502,
            detail="BigQuery query failed due to an unexpected backend error.",
        ) from exc
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    bytes_processed = int(job.total_bytes_processed or 0)
    return rows, bytes_processed, elapsed_ms


def rows_to_geojson(rows: list[dict[str, Any]], geom_key: str = "geojson") -> dict[str, Any]:
    features = []
    for row in rows:
        raw_geom = row.get(geom_key)
        if not raw_geom:
            continue
        try:
            geom = json.loads(raw_geom) if isinstance(raw_geom, str) else raw_geom
        except json.JSONDecodeError:
            continue
        props = {k: v for k, v in row.items() if k != geom_key}
        features.append({"type": "Feature", "geometry": geom, "properties": props})
    return {"type": "FeatureCollection", "features": features}


def validate_agent_sql(sql: str) -> str:
    """Fail-closed SQL safety gate for LLM-generated read-only spatial queries."""
    cleaned = sql.strip()
    cleaned = re.sub(r"^```(?:sql)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()
    cleaned = cleaned.rstrip(";").strip()
    if ";" in cleaned:
        raise ValueError("Only a single SELECT statement is allowed.")
    if not re.match(r"^(SELECT|WITH)\b", cleaned, flags=re.I):
        raise ValueError("Only read-only SELECT / WITH queries are permitted.")
    forbidden = re.compile(
        r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|EXPORT|LOAD|CALL|EXECUTE|EXTERNAL_QUERY)\b",
        flags=re.I,
    )
    if forbidden.search(cleaned):
        raise ValueError("Forbidden DDL/DML keyword detected in generated SQL.")

    allowed_prefix = f"{PROJECT_ID}.{DATASET}."
    table_refs = re.findall(r"`([^`]+)`", cleaned)
    if not table_refs:
        raise ValueError("Query must reference backtick-quoted tables in the demo dataset.")
    for ref in table_refs:
        if not ref.startswith(allowed_prefix):
            raise ValueError(f"Disallowed table reference outside demo dataset: {ref}")

    # Mandatory BigQuery dry-run statement, referenced_tables, cost, and syntax gate
    client = get_bq()
    dry_cfg = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
    try:
        dry_job = client.query(cleaned, job_config=dry_cfg, location=BQ_REGION)
    except GoogleAPIError as exc:
        logger.exception("BigQuery dry-run validation failed")
        raise ValueError("BigQuery dry-run validation rejected the generated SQL.") from exc

    if (dry_job.statement_type or "").upper() != "SELECT":
        raise ValueError("Only SELECT statements are permitted.")

    ref_tables = list(dry_job.referenced_tables or [])
    if not ref_tables:
        raise ValueError("Query must reference at least one table in the demo dataset.")
    for t in ref_tables:
        if (t.project, t.dataset_id) != (PROJECT_ID, DATASET):
            raise ValueError(
                f"Disallowed table reference outside demo dataset: {t.project}.{t.dataset_id}.{t.table_id}"
            )

    est_bytes = int(dry_job.total_bytes_processed or 0)
    if est_bytes > MAX_AGENT_DRY_RUN_BYTES:
        raise ValueError(
            f"Query scan ({est_bytes / (1024*1024):.1f} MB) exceeds safety cap "
            f"({MAX_AGENT_DRY_RUN_BYTES / (1024*1024):.0f} MB)."
        )
    return cleaned


class AskRequest(BaseModel):
    question: str = Field(..., min_length=3, max_length=500)


def act2_sql() -> str:
    return f"""
    WITH target_hub AS (
      SELECT hub_name, corridor_zone, hub_tier, geometry AS hub_geom
      FROM {fq('sg_transit_hubs')}
      WHERE hub_name = @hub_name
      LIMIT 1
    ),
    ring AS (
      SELECT
        'catchment_ring' AS feature_kind,
        hub_name AS label,
        CONCAT(corridor_zone, ' · ', hub_tier) AS category,
        CAST(@radius_m AS FLOAT64) AS distance_m,
        ST_ASGEOJSON(ST_BUFFER(hub_geom, @radius_m)) AS geojson
      FROM target_hub
    ),
    hub_pt AS (
      SELECT
        'hub' AS feature_kind,
        hub_name AS label,
        hub_tier AS category,
        0.0 AS distance_m,
        ST_ASGEOJSON(hub_geom) AS geojson
      FROM target_hub
    ),
    nearby_pois AS (
      SELECT
        'poi' AS feature_kind,
        p.place_name AS label,
        p.basic_category AS category,
        ROUND(ST_DISTANCE(p.geometry, h.hub_geom), 1) AS distance_m,
        ST_ASGEOJSON(p.geometry) AS geojson
      FROM {fq('sg_places')} p
      CROSS JOIN target_hub h
      WHERE ST_DWITHIN(p.geometry, h.hub_geom, @radius_m)
      ORDER BY distance_m ASC
      LIMIT 1200
    )
    SELECT * FROM ring
    UNION ALL SELECT * FROM hub_pt
    UNION ALL SELECT * FROM nearby_pois
    """


def act3_sql(zone_clause: str) -> str:
    return f"""
    SELECT
      CAST(s2_cell_13 AS STRING) AS s2_cell_id,
      ANY_VALUE(corridor_zone) AS corridor_zone,
      COUNT(*) AS poi_density,
      COUNT(DISTINCT basic_category) AS category_diversity,
      ST_ASGEOJSON(ST_BUFFER(ST_GEOGPOINT(ROUND(AVG(ST_X(geometry)), 3), ROUND(AVG(ST_Y(geometry)), 3)), 520, 2)) AS geojson
    FROM {fq('sg_places')}
    {zone_clause}
    GROUP BY s2_cell_13
    HAVING COUNT(*) >= @min_k
    ORDER BY poi_density DESC
    """


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(WEB_INDEX)


@app.get("/snapshot/sg_snapshot.json")
def serve_snapshot() -> FileResponse:
    snapshot_path = BASE_DIR / "web" / "snapshot" / "sg_snapshot.json"
    if not snapshot_path.is_file():
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return FileResponse(snapshot_path, media_type="application/json")


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "project_configured": bool(PROJECT_ID),
        "dataset": DATASET,
        "region": BQ_REGION,
        "model": GEMINI_MODEL,
    }


@app.get("/api/overview")
def get_overview(request: Request) -> dict[str, Any]:
    """Return live BigQuery dataset inventory, clustering metadata, and provenance."""
    check_act_rate_limit(request)
    sql = f"""
    WITH clustered AS (
      SELECT
        table_name,
        STRING_AGG(column_name, ', ' ORDER BY clustering_ordinal_position) AS clustered_by
      FROM `{PROJECT_ID}.{DATASET}.INFORMATION_SCHEMA.COLUMNS`
      WHERE clustering_ordinal_position IS NOT NULL
      GROUP BY table_name
    )
    SELECT
      t.table_name,
      t.table_type,
      COALESCE(s.row_count, 0) AS row_count,
      ROUND(COALESCE(s.size_bytes, 0) / 1024 / 1024, 2) AS size_mb,
      COALESCE(o.option_value, '') AS description_raw,
      COALESCE(c.clustered_by, '') AS clustered_by
    FROM `{PROJECT_ID}.{DATASET}.INFORMATION_SCHEMA.TABLES` t
    LEFT JOIN `{PROJECT_ID}.{DATASET}.__TABLES__` s
      ON t.table_name = s.table_id
    LEFT JOIN `{PROJECT_ID}.{DATASET}.INFORMATION_SCHEMA.TABLE_OPTIONS` o
      ON t.table_name = o.table_name AND o.option_name = 'description'
    LEFT JOIN clustered c
      ON t.table_name = c.table_name
    ORDER BY t.table_type, t.table_name
    """
    rows, bytes_proc, latency_ms = run_bq_query(sql)
    tables = []
    for r in rows:
        desc = str(r.get("description_raw", "")).strip('"').strip("'")
        tables.append({
            "table_name": r["table_name"],
            "table_type": r["table_type"],
            "row_count": int(r["row_count"]),
            "size_mb": float(r["size_mb"]),
            "clustered_by": r["clustered_by"] or "—",
            "description": desc,
        })

    hubs_sql = f"""
    SELECT hub_name, corridor_zone, hub_tier
    FROM {fq('sg_transit_hubs')}
    ORDER BY hub_name
    """
    hubs, _, _ = run_bq_query(hubs_sql)

    return {
        "dataset": DATASET,
        "region": BQ_REGION,
        "source": "Public Overture Maps Foundation (BigQuery Public Dataset, release 2026-11-18)",
        "architecture": "Open Parquet Bronze (Cloud Storage) -> Native BigQuery GEOGRAPHY Gold (CLUSTER BY geometry) -> Governed Views",
        "bounding_box": "Singapore (103.60E–104.05E, 1.22N–1.48N · WGS84 / EPSG:4326)",
        "tables": tables,
        "hubs": hubs,
        "bytes_processed": bytes_proc,
        "latency_ms": latency_ms,
        "sql": sql.strip(),
    }


@app.get("/api/act/1")
def act_1_backbone(
    request: Request,
    mode: str = Query("all", pattern="^(all|road|rail)$"),
) -> dict[str, Any]:
    """Act 1: Map the Singapore Walk-Cycle-Ride expressway & rail backbone."""
    check_act_rate_limit(request)
    mode_filter = ""
    if mode == "road":
        mode_filter = "AND subtype = 'road'"
    elif mode == "rail":
        mode_filter = "AND subtype = 'rail'"

    sql = f"""
    SELECT
      subtype,
      class,
      route_name,
      corridor_zone,
      length_km,
      ST_ASGEOJSON(geometry) AS geojson
    FROM {fq('sg_roads_rail')}
    WHERE ((subtype = 'road' AND class IN ('motorway', 'trunk')) OR subtype = 'rail')
      {mode_filter}
    ORDER BY length_km DESC
    LIMIT 4500
    """
    rows, bytes_proc, latency_ms = run_bq_query(sql)

    summary_sql = f"""
    SELECT
      subtype,
      class,
      COUNT(*) AS segments,
      ROUND(SUM(length_km), 1) AS total_km
    FROM {fq('sg_roads_rail')}
    WHERE ((subtype = 'road' AND class IN ('motorway', 'trunk')) OR subtype = 'rail')
      {mode_filter}
    GROUP BY 1, 2
    ORDER BY total_km DESC
    """
    summary_rows, b2, l2 = run_bq_query(summary_sql)

    total_km = round(sum(float(r["total_km"]) for r in summary_rows), 1)
    rail_km = round(sum(float(r["total_km"]) for r in summary_rows if r["subtype"] == "rail"), 1)
    road_km = round(sum(float(r["total_km"]) for r in summary_rows if r["subtype"] == "road"), 1)

    return {
        "act": 1,
        "title": "Act 1 · Singapore Transport Backbone (Native GEOGRAPHY + ST_LENGTH)",
        "story_question": "Where do Singapore's expressways and rail corridors connect our regional hubs?",
        "narrative": (
            f"Queried {len(rows):,} native WGS84 LineString segments clustered on geometry in {BQ_REGION} "
            f"in {latency_ms} ms ({(bytes_proc + b2)/1024:.0f} KB scanned) — zero external GIS server required."
        ),
        "metrics": [
            {"label": "Expressway & Trunk", "value": f"{road_km:,.1f} km"},
            {"label": "Rail Corridors", "value": f"{rail_km:,.1f} km"},
            {"label": "Rendered Segments", "value": f"{len(rows):,}"},
            {"label": "Query Latency", "value": f"{latency_ms} ms"},
        ],
        "geojson": rows_to_geojson(rows),
        "table_rows": summary_rows,
        "sql": sql.strip(),
        "bytes_processed": bytes_proc + b2,
        "latency_ms": latency_ms + l2,
        "region": BQ_REGION,
        "view_state": {"longitude": 103.8198, "latitude": 1.3521, "zoom": 11.1},
    }


@app.get("/api/act/2")
def act_2_catchment(
    request: Request,
    hub: str = Query("Jurong East MRT"),
    radius_m: int = Query(500, ge=200, le=1500),
) -> dict[str, Any]:
    """Act 2: First/Last-Mile Hub Walking Catchment (ST_BUFFER + ST_DWITHIN + ST_DISTANCE)."""
    check_act_rate_limit(request)
    sql = act2_sql()
    params = [
        bigquery.ScalarQueryParameter("hub_name", "STRING", hub),
        bigquery.ScalarQueryParameter("radius_m", "INT64", radius_m),
    ]
    rows, bytes_proc, latency_ms = run_bq_query(sql, params=params)
    if not rows:
        raise HTTPException(status_code=404, detail=f"Transit hub not found: {hub}")

    compare_sql = f"""
    SELECT
      h.hub_name,
      h.corridor_zone,
      h.hub_tier,
      COUNT(p.id) AS amenities_in_radius,
      COUNT(DISTINCT p.basic_category) AS category_diversity,
      ROUND(AVG(ST_DISTANCE(p.geometry, h.geometry)), 0) AS avg_walk_m
    FROM {fq('sg_transit_hubs')} h
    LEFT JOIN {fq('sg_places')} p
      ON ST_DWITHIN(p.geometry, h.geometry, @radius_m)
    GROUP BY 1, 2, 3
    ORDER BY amenities_in_radius DESC
    """
    cmp_rows, b2, l2 = run_bq_query(
        compare_sql,
        params=[bigquery.ScalarQueryParameter("radius_m", "INT64", radius_m)],
    )

    pois = [r for r in rows if r["feature_kind"] == "poi"]
    hub_row = next((r for r in rows if r["feature_kind"] == "hub"), None)
    hub_coords = json.loads(hub_row["geojson"])["coordinates"] if hub_row else [103.8198, 1.3521]
    selected_stats = next((r for r in cmp_rows if r["hub_name"] == hub), None)
    total_in_radius = int(selected_stats["amenities_in_radius"]) if selected_stats else len(pois)
    diversity = int(selected_stats["category_diversity"]) if selected_stats else 0
    avg_walk = selected_stats["avg_walk_m"] if selected_stats and selected_stats["avg_walk_m"] is not None else 0

    return {
        "act": 2,
        "title": f"Act 2 · {hub} ({radius_m}m Walk-Cycle-Ride Catchment)",
        "story_question": "Which transit hubs have dense walking catchments vs. first/last-mile gaps?",
        "narrative": (
            f"BigQuery spatial join (ST_DWITHIN + ST_BUFFER) found {total_in_radius:,} amenities across "
            f"{diversity} categories within {radius_m}m of {hub} (avg walk {avg_walk}m) in {latency_ms} ms."
        ),
        "metrics": [
            {"label": f"Amenities <= {radius_m}m", "value": f"{total_in_radius:,}"},
            {"label": "Category Diversity", "value": f"{diversity}"},
            {"label": "Avg Walk Distance", "value": f"{avg_walk} m"},
            {"label": "Bytes Scanned", "value": f"{(bytes_proc + b2)/1024:.0f} KB"},
        ],
        "geojson": rows_to_geojson(rows),
        "table_rows": cmp_rows,
        "sql": sql.replace("@hub_name", f"'{hub}'").replace("@radius_m", str(radius_m)).strip(),
        "bytes_processed": bytes_proc + b2,
        "latency_ms": latency_ms + l2,
        "region": BQ_REGION,
        "view_state": {"longitude": hub_coords[0], "latitude": hub_coords[1], "zoom": 14.3},
    }


@app.get("/api/act/3")
def act_3_s2_heatmap(
    request: Request,
    zone: str = Query("ALL", pattern="^(ALL|West|North|Central|East)$"),
    min_k: int = Query(default=10, ge=10, le=500),
) -> dict[str, Any]:
    """Act 3: Island-Wide Privacy-Safe Server-Side S2 Density Grid (minimum-count suppression (k >= 10) + zone scoping)."""
    check_act_rate_limit(request)
    zone_clause = "" if zone == "ALL" else "WHERE corridor_zone = @zone"
    sql = act3_sql(zone_clause)
    params = [bigquery.ScalarQueryParameter("min_k", "INT64", min_k)]
    if zone != "ALL":
        params.append(bigquery.ScalarQueryParameter("zone", "STRING", zone))

    rows, bytes_proc, latency_ms = run_bq_query(sql, params=params)

    zone_summary_sql = f"""
    SELECT
      corridor_zone,
      COUNT(*) AS active_s2_cells,
      SUM(poi_density) AS total_places_in_cells,
      MAX(poi_density) AS peak_cell_density
    FROM (
      SELECT
        s2_cell_13,
        ANY_VALUE(corridor_zone) AS corridor_zone,
        COUNT(*) AS poi_density
      FROM {fq('sg_places')}
      {zone_clause}
      GROUP BY s2_cell_13
      HAVING COUNT(*) >= @min_k
    )
    GROUP BY 1
    ORDER BY total_places_in_cells DESC
    """
    z_rows, b2, l2 = run_bq_query(zone_summary_sql, params=params)
    peak = max((int(r["poi_density"]) for r in rows), default=0)
    total_pts = sum(int(r["poi_density"]) for r in rows)

    return {
        "act": 3,
        "title": f"Act 3 · Privacy-Safe S2 Density Grid (k >= {min_k}, Zone: {zone})",
        "story_question": "Where should planners prioritize feeder capacity without shipping raw coordinates?",
        "narrative": (
            f"Server-side S2 Level-13 aggregation compressed {total_pts:,} points into {len(rows):,} "
            f"minimum-count suppressed (k >= {min_k}) synthetic cell polygons inside BigQuery (zero raw POI coordinates sent to the browser). "
            f"Use the Zone filter to simulate agency Row-Level Security scoping."
        ),
        "metrics": [
            {"label": "Governed S2 Cells", "value": f"{len(rows):,}"},
            {"label": "Points Aggregated", "value": f"{total_pts:,}"},
            {"label": "Peak Cell Density", "value": f"{peak:,}"},
            {"label": "Privacy Floor", "value": f"k >= {min_k}"},
        ],
        "geojson": rows_to_geojson(rows),
        "table_rows": z_rows,
        "sql": sql.replace("@min_k", str(min_k)).replace("@zone", f"'{zone}'").strip(),
        "bytes_processed": bytes_proc + b2,
        "latency_ms": latency_ms + l2,
        "region": BQ_REGION,
        "view_state": {"longitude": 103.8198, "latitude": 1.3521, "zoom": 11.2},
    }


AGENT_SCHEMA_PROMPT = """You are a senior BigQuery Geospatial SQL expert for a Singapore Urban Mobility ("Walk-Cycle-Ride") demo.
Generate ONE valid, read-only GoogleSQL SELECT statement answering the user's question against ONLY these tables/views in `{project}.{dataset}`:

1. `{project}.{dataset}.sg_roads_rail`
   - Columns: id (STRING), subtype ('road' | 'rail'), class ('motorway', 'trunk', 'primary', 'subway', 'rail', etc.), route_name (STRING), corridor_zone ('West'|'North'|'Central'|'East'), length_km (FLOAT64), geometry (GEOGRAPHY LineString)
2. `{project}.{dataset}.sg_places`
   - Columns: id (STRING), place_name (STRING), basic_category (STRING), confidence (FLOAT64), corridor_zone ('West'|'North'|'Central'|'East'), s2_cell_13 (INT64), geometry (GEOGRAPHY Point)
   - `sg_places.basic_category` uses lowercase snake_case Overture values (e.g., `'park'`, `'bus_station'`, `'train_station'`, `'subway_station'`, `'restaurant'`, `'cafe'`, `'school'`, `'supermarket'`); always match categories case-insensitively with `LOWER(basic_category) LIKE '%park%'` instead of exact capitalized strings.
3. `{project}.{dataset}.sg_transit_hubs`
   - Columns: hub_name (STRING: 'Jurong East MRT', 'Tuas Link MRT', 'Woodlands MRT', 'Raffles Place MRT', 'Orchard MRT', 'Marina Bay MRT', 'HarbourFront MRT', 'Paya Lebar MRT', 'Tampines MRT', 'Expo MRT'), corridor_zone (STRING), hub_tier (STRING), geometry (GEOGRAPHY Point)
4. `{project}.{dataset}.v_sg_s2_density_k10`
   - Columns: s2_cell_13 (INT64), corridor_zone (STRING), poi_density (INT64), category_diversity (INT64), cell_hull (GEOGRAPHY Polygon), cell_centroid (GEOGRAPHY Point)
5. `{project}.{dataset}.v_sg_hub_catchment_500m`
   - Columns: hub_name (STRING), corridor_zone (STRING), hub_tier (STRING), amenities_within_500m (INT64), distinct_categories (INT64), avg_distance_m (FLOAT64), hub_geometry (GEOGRAPHY Point), catchment_ring_500m (GEOGRAPHY Polygon)

STRICT RULES:
- Return ONLY a JSON object with keys: "sql" (string), "headline" (short 1-line title), "explanation" (1-2 sentences describing the spatial approach).
- ALWAYS backtick-quote fully qualified table names: `{project}.{dataset}.<table>`.
- ALWAYS include a column aliased as `geojson` using `ST_ASGEOJSON(...)` so the result renders on the map (e.g., `ST_ASGEOJSON(catchment_ring_500m) AS geojson`, `ST_ASGEOJSON(cell_hull) AS geojson`, or `ST_ASGEOJSON(geometry) AS geojson`).
- Keep output <= 500 rows (`LIMIT 500` max).
- Use `ST_DWITHIN(g1, g2, meters)` for radius joins, `ST_DISTANCE(g1, g2)` for meters, `ST_LENGTH(g) / 1000` for km.
- For privacy-safe island-wide density questions, query `v_sg_s2_density_k10` or aggregate by `s2_cell_13` with `HAVING COUNT(*) >= 10`.
- NEVER put a GEOGRAPHY column in GROUP BY (BigQuery forbids grouping by GEOGRAPHY); use `ANY_VALUE(geometry)` or `ST_UNION_AGG(geometry)` instead.
- Single SELECT/WITH statement only; no DDL/DML; no trailing semicolon.
"""


@app.post("/api/ask")
def act_4_ask_agent(req: AskRequest, request: Request) -> dict[str, Any]:
    """Act 4: Natural-Language Spatial Agent -> Validated BigQuery SQL -> Live Map."""
    check_ask_rate_limit(get_client_ip(request))
    client = get_genai()
    system_instruction = AGENT_SCHEMA_PROMPT.format(project=PROJECT_ID, dataset=DATASET)

    t0 = time.perf_counter()
    try:
        resp = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=req.question,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=0.0,
                response_mime_type="application/json",
            ),
        )
    except Exception as exc:
        logger.exception("Gemini SQL generation failed")
        raise HTTPException(
            status_code=502,
            detail="Spatial AI agent failed to generate a query. Please retry.",
        ) from exc

    llm_ms = int((time.perf_counter() - t0) * 1000)
    raw_text = (resp.text or "").strip()
    try:
        parsed = json.loads(raw_text)
        raw_sql = str(parsed["sql"])
        headline = str(parsed.get("headline") or "Spatial Agent Query Result")
        explanation = str(parsed.get("explanation") or "")
    except Exception as exc:
        logger.exception("Invalid JSON returned by Gemini agent")
        raise HTTPException(
            status_code=502,
            detail="Spatial AI agent returned an invalid response format. Please retry.",
        ) from exc

    try:
        safe_sql = validate_agent_sql(raw_sql)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"SQL safety/dry-run validation failed: {exc}",
        ) from exc
    except Exception as exc:
        logger.exception("Unexpected error validating agent SQL")
        raise HTTPException(
            status_code=400,
            detail="SQL safety/dry-run validation failed.",
        ) from exc

    rows, bytes_proc, bq_ms = run_bq_query(
        safe_sql,
        max_bytes=MAX_AGENT_DRY_RUN_BYTES,
        job_timeout_ms=15000,
        max_results=500,
        result_timeout=20.0,
    )
    geojson = rows_to_geojson(rows, geom_key="geojson")
    table_preview = [
        {k: v for k, v in r.items() if k != "geojson"}
        for r in rows[:50]
    ]

    # Auto-center map on first returned feature if available
    view_state = {"longitude": 103.8198, "latitude": 1.3521, "zoom": 11.2}
    if geojson["features"]:
        g0 = geojson["features"][0]["geometry"]
        coords = g0.get("coordinates")
        if g0.get("type") == "Point" and isinstance(coords, list) and len(coords) >= 2:
            view_state = {"longitude": coords[0], "latitude": coords[1], "zoom": 12.8}
        elif g0.get("type") == "Polygon" and coords and coords[0]:
            ring = coords[0]
            lng = sum(p[0] for p in ring) / len(ring)
            lat = sum(p[1] for p in ring) / len(ring)
            view_state = {"longitude": lng, "latitude": lat, "zoom": 11.8}

    return {
        "act": 4,
        "title": f"Act 4 · {headline}",
        "story_question": req.question,
        "narrative": (
            f"{explanation} Executed live on BigQuery ({BQ_REGION}) in {bq_ms} ms "
            f"(LLM SQL synthesis {llm_ms} ms · {bytes_proc / 1024:.0f} KB scanned · "
            f"{len(rows)} rows / {len(geojson['features'])} map features)."
        ),
        "metrics": [
            {"label": "Returned Rows", "value": f"{len(rows):,}"},
            {"label": "Plotted Features", "value": f"{len(geojson['features']):,}"},
            {"label": "BQ Latency", "value": f"{bq_ms} ms"},
            {"label": "LLM Latency", "value": f"{llm_ms} ms"},
        ],
        "geojson": geojson,
        "table_rows": table_preview,
        "sql": safe_sql,
        "bytes_processed": bytes_proc,
        "latency_ms": bq_ms + llm_ms,
        "region": BQ_REGION,
        "view_state": view_state,
    }
