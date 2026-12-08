#!/usr/bin/env python3
"""Export and validate the static snapshot JSON for Two-Surface GitHub Pages hosting."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html
import json
import math
import os
import pathlib
import re
import sys
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "web" / "snapshot" / "sg_snapshot.json"
MAX_TOTAL_BYTES = 2_000_000
TARGET_TOTAL_BYTES = 1_800_000
MAX_ACT1_BYTES = 850_000
MAX_ACT4_ENTRY_BYTES = 250_000
ATTRIBUTION = "© Overture Maps Foundation; includes © OpenStreetMap contributors (ODbL)"

# Approximate meters per degree at Singapore mean latitude (1.3521 N)
_METERS_PER_LAT = 110_574.0
_METERS_PER_LNG = 111_320.0 * math.cos(math.radians(1.3521))


def _perp_dist_m(pt: list[float], start: list[float], end: list[float]) -> float:
    px, py = pt[0] * _METERS_PER_LNG, pt[1] * _METERS_PER_LAT
    sx, sy = start[0] * _METERS_PER_LNG, start[1] * _METERS_PER_LAT
    ex, ey = end[0] * _METERS_PER_LNG, end[1] * _METERS_PER_LAT
    dx, dy = ex - sx, ey - sy
    if dx == 0.0 and dy == 0.0:
        return math.hypot(px - sx, py - sy)
    t = max(0.0, min(1.0, ((px - sx) * dx + (py - sy) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (sx + t * dx), py - (sy + t * dy))


def _dp_simplify_line(coords: list[list[float]], tol_m: float) -> list[list[float]]:
    if tol_m <= 0 or len(coords) <= 2:
        return [[round(c[0], 5), round(c[1], 5)] for c in coords]
    keep = [False] * len(coords)
    keep[0] = True
    keep[-1] = True
    stack = [(0, len(coords) - 1)]
    while stack:
        lo, hi = stack.pop()
        if hi - lo <= 1:
            continue
        max_d = -1.0
        max_i = -1
        for i in range(lo + 1, hi):
            d = _perp_dist_m(coords[i], coords[lo], coords[hi])
            if d > max_d:
                max_d = d
                max_i = i
        if max_d > tol_m and max_i != -1:
            keep[max_i] = True
            stack.append((lo, max_i))
            stack.append((max_i, hi))
    return [[round(coords[i][0], 5), round(coords[i][1], 5)] for i in range(len(coords)) if keep[i]]


def _round_coords(obj: Any, decimals: int = 5) -> Any:
    if isinstance(obj, list):
        if obj and isinstance(obj[0], (int, float)):
            return [round(float(x), decimals) for x in obj[:2]]
        return [_round_coords(item, decimals) for item in obj]
    return obj


def _redact_route_patterns(obj: Any, patterns: list[re.Pattern[str]], replacement: str = "Regional Corridor") -> Any:
    if isinstance(obj, str):
        return replacement if any(p.search(obj) for p in patterns) else obj
    if isinstance(obj, list):
        return [_redact_route_patterns(v, patterns, replacement) for v in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("routes", "route_name"):
                out[k] = _redact_route_patterns(v, patterns, replacement)
            else:
                out[k] = _redact_route_patterns(v, patterns, replacement) if isinstance(v, (dict, list)) else v
        return out
    return obj


def _deep_replace_str(obj: Any, old: str, new: str) -> Any:
    if isinstance(obj, str):
        return obj.replace(old, new)
    if isinstance(obj, list):
        return [_deep_replace_str(v, old, new) for v in obj]
    if isinstance(obj, dict):
        return {
            (k.replace(old, new) if isinstance(k, str) else k): _deep_replace_str(v, old, new)
            for k, v in obj.items()
        }
    return obj


def _strip_place_names(obj: Any) -> Any:
    if isinstance(obj, list):
        return [_strip_place_names(v) for v in obj]
    if isinstance(obj, dict):
        return {
            k: _strip_place_names(v)
            for k, v in obj.items()
            if not (isinstance(k, str) and k.lower() == "place_name")
        }
    return obj


def _has_place_name_key(obj: Any) -> bool:
    if isinstance(obj, list):
        return any(_has_place_name_key(v) for v in obj)
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() == "place_name":
                return True
            if _has_place_name_key(v):
                return True
    return False


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _extract_preset_prompts(index_path: pathlib.Path) -> list[str]:
    text = index_path.read_text(encoding="utf-8")
    matches = re.findall(r'class="chip"[^>]*onclick="usePrompt\(\'([^\']+)\'\)"', text)
    prompts = [html.unescape(m).strip() for m in matches if m.strip()]
    if len(prompts) != 4:
        raise RuntimeError(f"Expected 4 preset chip prompts in {index_path}, found {len(prompts)}")
    return prompts


def export_snapshot(
    project_arg: str,
    out_path: pathlib.Path,
    include_place_names: bool,
    redact_patterns_file: str = "",
) -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    os.chdir(REPO_ROOT)

    from dotenv import load_dotenv
    from google.cloud import bigquery
    from starlette.requests import Request

    load_dotenv(REPO_ROOT / ".env", override=False)
    project_id = (project_arg or os.getenv("GCP_PROJECT_ID", "")).strip()
    if not project_id or project_id == "example-project-id":
        raise SystemExit(
            "Refusing export: set a live GCP_PROJECT_ID via --project or .env (cannot be empty or example-project-id)."
        )
    os.environ["GCP_PROJECT_ID"] = project_id

    import app.main as main  # noqa: E402

    main.PROJECT_ID = project_id
    main.ACT_RATE_LIMIT_PER_MIN = 10_000
    main.ASK_RATE_LIMIT_PER_MIN = 10_000
    main._act_hits.clear()
    main._ask_hits.clear()

    stub_req = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 0)})

    print("Fetching overview...")
    overview = main.get_overview(stub_req)

    print("Fetching Act 1 (all, road, rail)...")
    act1_all = main.act_1_backbone(stub_req, mode="all")
    act1_road = main.act_1_backbone(stub_req, mode="road")
    act1_rail = main.act_1_backbone(stub_req, mode="rail")

    all_raw_features = act1_all["geojson"]["features"]
    if len(all_raw_features) > 4500:
        raise RuntimeError(f"Act 1 returned {len(all_raw_features)} features (> 4500 LIMIT).")
    if len(all_raw_features) == 4500:
        print("  Note: Act 1 'all' hit SQL LIMIT 4500 (unioning road + rail with in_all flag).")

    def _feat_key(feat: dict[str, Any]) -> tuple[Any, ...]:
        props = feat.get("properties", {})
        geom = feat.get("geometry", {})
        return (
            props.get("subtype"),
            props.get("class"),
            str(props.get("route_name") or ""),
            props.get("corridor_zone"),
            round(float(props.get("length_km") or 0.0), 4),
            json.dumps(geom.get("coordinates"), separators=(",", ":")),
        )

    union_features: list[tuple[dict[str, Any], int]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for feat in all_raw_features:
        k = _feat_key(feat)
        seen_keys.add(k)
        union_features.append((feat, 1))
    for extra_payload in (act1_road, act1_rail):
        for feat in extra_payload["geojson"]["features"]:
            k = _feat_key(feat)
            if k not in seen_keys:
                seen_keys.add(k)
                union_features.append((feat, 0))

    route_to_idx: dict[str, int] = {}
    routes: list[str] = []
    for feat, _ in union_features:
        rname = str(feat.get("properties", {}).get("route_name") or "")
        if rname not in route_to_idx:
            route_to_idx[rname] = len(routes)
            routes.append(rname)

    modes_meta = {}
    for mode_name, payload in (("all", act1_all), ("road", act1_road), ("rail", act1_rail)):
        modes_meta[mode_name] = {
            "summary_rows": payload["table_rows"],
            "sql": payload["sql"],
            "bytes_processed": payload["bytes_processed"],
            "latency_ms": payload["latency_ms"],
        }

    act1_section: dict[str, Any] | None = None
    chosen_tol = 0
    for tol_m in (0, 5, 10, 20, 35):
        encoded_feats = []
        for feat, in_all in union_features:
            props = feat["properties"]
            geom = feat["geometry"]
            gtype = geom["type"]
            if gtype == "LineString":
                coords = _dp_simplify_line(geom["coordinates"], tol_m)
            elif gtype == "MultiLineString":
                coords = [_dp_simplify_line(line, tol_m) for line in geom["coordinates"]]
            else:
                raise RuntimeError(f"Unexpected Act 1 geometry type: {gtype}")
            rname = str(props.get("route_name") or "")
            encoded_feats.append([
                props.get("subtype"),
                props.get("class"),
                route_to_idx[rname],
                props.get("corridor_zone"),
                round(float(props.get("length_km") or 0.0), 3),
                coords,
                in_all,
            ])
        candidate = {
            "routes": routes,
            "features": encoded_feats,
            "modes": modes_meta,
        }
        candidate_scrubbed = _deep_replace_str(candidate, project_id, "example-project-id")
        size = len(_json_bytes(candidate_scrubbed))
        print(f"  Act 1 simplify={tol_m}m -> {size:,} bytes ({len(encoded_feats)} union features)")
        if size <= MAX_ACT1_BYTES:
            act1_section = candidate_scrubbed
            chosen_tol = tol_m
            break
    if act1_section is None:
        raise RuntimeError(f"Act 1 still exceeds {MAX_ACT1_BYTES} bytes even at 35m simplification.")

    print("Fetching Act 2 (10 hubs distance-stratified @ 0..1200m + 20 radius comparison tables)...")
    hub_names = [h["hub_name"] for h in overview["hubs"]]
    cat_to_idx: dict[str, int] = {}
    categories: list[str] = []
    hubs_data: dict[str, Any] = {}
    compare_by_radius: dict[str, Any] = {}

    stratified_sql = f"""
    WITH target_hub AS (
      SELECT geometry AS hub_geom
      FROM {main.fq('sg_transit_hubs')}
      WHERE hub_name = @hub_name
      LIMIT 1
    ),
    banded AS (
      SELECT
        p.place_name AS label,
        p.basic_category AS category,
        ROUND(ST_DISTANCE(p.geometry, h.hub_geom), 1) AS distance_m,
        ST_ASGEOJSON(p.geometry) AS geojson,
        ROW_NUMBER() OVER (
          PARTITION BY CAST(FLOOR(ST_DISTANCE(p.geometry, h.hub_geom) / 50.0) AS INT64)
          ORDER BY ST_DISTANCE(p.geometry, h.hub_geom) ASC
        ) AS band_rn
      FROM {main.fq('sg_places')} p
      CROSS JOIN target_hub h
      WHERE ST_DWITHIN(p.geometry, h.hub_geom, 1200)
    )
    SELECT label, category, distance_m, geojson
    FROM banded
    WHERE band_rn <= 50
    ORDER BY distance_m ASC
    """

    for i, hub_name in enumerate(hub_names):
        res = main.act_2_catchment(stub_req, hub=hub_name, radius_m=1200)
        if i == 0:
            compare_by_radius["1200"] = {
                "cmp_rows": res["table_rows"],
                "bytes_processed": res["bytes_processed"],
                "latency_ms": res["latency_ms"],
            }
        hub_meta = next((r for r in res["table_rows"] if r["hub_name"] == hub_name), None)
        hub_feat = next((f for f in res["geojson"]["features"] if f["properties"].get("feature_kind") == "hub"), None)
        if not hub_feat or not hub_meta:
            raise RuntimeError(f"Missing hub metadata/geometry for {hub_name}")
        h_coords = [round(float(c), 5) for c in hub_feat["geometry"]["coordinates"][:2]]

        strat_rows, _, _ = main.run_bq_query(
            stratified_sql,
            params=[bigquery.ScalarQueryParameter("hub_name", "STRING", hub_name)],
        )
        pois_encoded = []
        for sr in strat_rows:
            cat = str(sr.get("category") or "unknown")
            if cat not in cat_to_idx:
                cat_to_idx[cat] = len(categories)
                categories.append(cat)
            geom = json.loads(sr["geojson"]) if isinstance(sr["geojson"], str) else sr["geojson"]
            pcoords = geom["coordinates"]
            dist = round(float(sr.get("distance_m") or 0.0), 1)
            if dist > 1200.0:
                raise RuntimeError(f"Act 2 POI distance {dist} > 1200m for {hub_name}")
            entry = [round(float(pcoords[0]), 5), round(float(pcoords[1]), 5), dist, cat_to_idx[cat]]
            if include_place_names:
                entry.append(str(sr.get("label") or ""))
            pois_encoded.append(entry)

        if int(hub_meta.get("amenities_in_radius") or 0) > 500:
            max_dist = max((p[2] for p in pois_encoded), default=0.0)
            if max_dist < 1080.0:
                raise RuntimeError(f"Dense hub {hub_name} stratified sample max_dist={max_dist} < 1080.0m")

        hubs_data[hub_name] = {
            "coords": h_coords,
            "zone": hub_meta["corridor_zone"],
            "tier": hub_meta["hub_tier"],
            "pois": pois_encoded,
        }

    default_hub = "Jurong East MRT" if "Jurong East MRT" in hubs_data else hub_names[0]
    for r in range(250, 1200, 50):
        res_r = main.act_2_catchment(stub_req, hub=default_hub, radius_m=r)
        compare_by_radius[str(r)] = {
            "cmp_rows": res_r["table_rows"],
            "bytes_processed": res_r["bytes_processed"],
            "latency_ms": res_r["latency_ms"],
        }

    act2_section = {
        "sql_template": main.act2_sql().strip(),
        "categories": categories,
        "hubs": hubs_data,
        "compare_by_radius": compare_by_radius,
    }

    print("Fetching Act 3 (5 zone variants @ k >= 10)...")
    zones = ("ALL", "Central", "West", "East", "North")
    sql_by_zone: dict[str, str] = {}
    variants: dict[str, Any] = {}
    for z in zones:
        zone_clause = "" if z == "ALL" else "WHERE corridor_zone = @zone"
        sql_by_zone[z] = main.act3_sql(zone_clause).strip()
        res_z = main.act_3_s2_heatmap(stub_req, zone=z, min_k=10)
        cells = []
        for feat in res_z["geojson"]["features"]:
            props = feat["properties"]
            geom = feat["geometry"]
            if geom["type"] != "Polygon":
                raise RuntimeError(f"Expected Polygon in Act 3, got {geom['type']}")
            ring = [[round(float(c[0]), 5), round(float(c[1]), 5)] for c in geom["coordinates"][0]]
            if ring and ring[0] != ring[-1]:
                ring.append(list(ring[0]))
            if len(ring) > 17:
                raise RuntimeError(f"Act 3 ring exceeds 17 vertices: {len(ring)}")
            density = int(props["poi_density"])
            if density < 10:
                raise RuntimeError(f"Act 3 cell below k=10 floor: {density}")
            cells.append([
                str(props["s2_cell_id"]),
                props["corridor_zone"],
                density,
                int(props["category_diversity"]),
                ring,
            ])
        variants[z] = {
            "cells": cells,
            "bytes_processed": res_z["bytes_processed"],
            "latency_ms": res_z["latency_ms"],
        }

    act3_section = {
        "sql_by_zone": sql_by_zone,
        "k_floor": 10,
        "variants": variants,
    }

    print("Fetching Act 4 (4 preset Spatial Agent prompts)...")
    preset_prompts = _extract_preset_prompts(REPO_ROOT / "web" / "index.html")
    act4_section: dict[str, Any] = {}
    for prompt in preset_prompts:
        norm_key = " ".join(prompt.lower().split())
        res_a4 = main.act_4_ask_agent(main.AskRequest(question=prompt), stub_req)
        feats_a4 = res_a4.get("geojson", {}).get("features", [])
        rows_a4 = res_a4.get("table_rows", [])
        if len(feats_a4) == 0 or len(rows_a4) == 0:
            raise RuntimeError(
                f"Act 4 preset '{prompt}' returned empty output (features={len(feats_a4)}, table_rows={len(rows_a4)})"
            )
        for feat in feats_a4:
            geom = feat.get("geometry")
            if geom and "coordinates" in geom:
                geom["coordinates"] = _round_coords(geom["coordinates"], 5)
        if not include_place_names:
            res_a4 = _strip_place_names(res_a4)
        res_a4 = _deep_replace_str(res_a4, project_id, "example-project-id")
        entry_size = len(_json_bytes(res_a4))
        if entry_size > MAX_ACT4_ENTRY_BYTES:
            raise RuntimeError(f"Act 4 entry for '{prompt}' is {entry_size:,} bytes (> {MAX_ACT4_ENTRY_BYTES:,})")
        act4_section[norm_key] = res_a4

    snapshot = {
        "meta": {
            "schema_version": 1,
            "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "region": main.BQ_REGION,
            "model": main.GEMINI_MODEL,
            "act1_simplify_m": chosen_tol,
            "include_place_names": include_place_names,
            "attribution": ATTRIBUTION,
        },
        "overview": overview,
        "act1": act1_section,
        "act2": act2_section,
        "act3": act3_section,
        "act4": act4_section,
    }

    if not include_place_names:
        snapshot = _strip_place_names(snapshot)
    if redact_patterns_file:
        pat_lines = [
            ln.strip()
            for ln in pathlib.Path(redact_patterns_file).read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        if pat_lines:
            compiled = [re.compile(p, re.IGNORECASE) for p in pat_lines]
            snapshot["act1"]["routes"] = _redact_route_patterns(snapshot["act1"]["routes"], compiled)
            snapshot["act4"] = _redact_route_patterns(snapshot["act4"], compiled)
    snapshot = _deep_replace_str(snapshot, project_id, "example-project-id")

    raw_bytes = _json_bytes(snapshot)
    total_bytes = len(raw_bytes)
    if total_bytes > MAX_TOTAL_BYTES:
        raise RuntimeError(f"Snapshot size {total_bytes:,} bytes exceeds limit {MAX_TOTAL_BYTES:,}")
    if total_bytes > TARGET_TOTAL_BYTES:
        print(f"  WARN: Snapshot size {total_bytes:,} bytes exceeds target {TARGET_TOTAL_BYTES:,} (under hard cap {MAX_TOTAL_BYTES:,})")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(raw_bytes)

    print(f"\nWrote {out_path} ({total_bytes:,} bytes / {total_bytes / 1024 / 1024:.2f} MB):")
    for sec in ("meta", "overview", "act1", "act2", "act3", "act4"):
        sec_bytes = len(_json_bytes(snapshot[sec]))
        print(f"  {sec:10s}: {sec_bytes:>9,} bytes")


def _read_dotenv_project(env_path: pathlib.Path) -> str:
    if not env_path.is_file():
        return ""
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        if k.strip() == "GCP_PROJECT_ID":
            return v.strip().strip('"').strip("'")
    return ""


def validate_snapshot(
    path: pathlib.Path,
    project_arg: str | None = None,
    allow_no_project_check: bool = False,
) -> None:
    if not path.is_file():
        raise AssertionError(f"Snapshot file does not exist: {path}")
    raw = path.read_bytes()
    if not raw:
        raise AssertionError(f"Snapshot file is empty: {path}")
    if len(raw) > MAX_TOTAL_BYTES:
        raise AssertionError(f"Snapshot exceeds {MAX_TOTAL_BYTES} bytes: {len(raw)}")

    text = raw.decode("utf-8")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise AssertionError("Snapshot root must be a JSON object")

    meta = data.get("meta")
    if not isinstance(meta, dict) or meta.get("schema_version") != 1:
        raise AssertionError("Missing or invalid meta.schema_version == 1")

    if "example-project-id" not in text:
        raise AssertionError("Expected placeholder 'example-project-id' in snapshot")

    if project_arg is not None:
        check_project = project_arg.strip()
    else:
        check_project = os.environ.get("GCP_PROJECT_ID", "").strip()
        if not check_project:
            check_project = _read_dotenv_project(pathlib.Path.cwd() / ".env")

    if not check_project or check_project == "example-project-id":
        if not allow_no_project_check:
            raise AssertionError(
                "No real GCP_PROJECT_ID available for leak check (set --project, GCP_PROJECT_ID, or .env in CWD; or pass --allow-no-project-check)."
            )
    elif check_project in text:
        raise AssertionError("Real GCP_PROJECT_ID leaked into snapshot JSON!")

    include_names = bool(meta.get("include_place_names", False))
    if not include_names and _has_place_name_key(data):
        raise AssertionError("Found 'place_name' key while meta.include_place_names is false")

    # Act 1 union checks
    act1 = data.get("act1", {})
    a1_feats = act1.get("features", [])
    if not a1_feats:
        raise AssertionError("Act 1 features missing")
    in_all_count = sum(1 for f in a1_feats if len(f) >= 7 and f[6] == 1)
    if in_all_count != 4500:
        raise AssertionError(f"Expected 4500 Act 1 in_all features, found {in_all_count}")

    # Act 2 bounds + stratified coverage on dense hubs
    act2 = data.get("act2", {})
    hubs = act2.get("hubs", {})
    if not hubs:
        raise AssertionError("Act 2 hubs missing")
    cmp_1200 = {
        r["hub_name"]: int(r.get("amenities_in_radius") or 0)
        for r in act2.get("compare_by_radius", {}).get("1200", {}).get("cmp_rows", [])
    }
    for hub_name, hub_obj in hubs.items():
        pois = hub_obj.get("pois", [])
        for poi in pois:
            dist = poi[2]
            if not (0 <= dist <= 1200):
                raise AssertionError(f"Act 2 POI distance out of range for {hub_name}: {dist}")
        if cmp_1200.get(hub_name, 0) > 500:
            max_dist = max((poi[2] for poi in pois), default=0.0)
            if max_dist < 1080.0:
                raise AssertionError(
                    f"Dense hub {hub_name} (>500 POIs at 1200m) has max POI dist {max_dist} < 1080.0m"
                )

    # Act 3 privacy & ring closure
    act3 = data.get("act3", {})
    variants = act3.get("variants", {})
    if not variants:
        raise AssertionError("Act 3 variants missing")
    for zone, variant in variants.items():
        for cell in variant.get("cells", []):
            density = cell[2]
            ring = cell[4]
            if density < 10:
                raise AssertionError(f"Act 3 cell in {zone} violates k>=10: {density}")
            if not isinstance(ring, list) or len(ring) < 4 or len(ring) > 17 or ring[0] != ring[-1]:
                raise AssertionError(f"Act 3 cell in {zone} has invalid/unclosed ring (len={len(ring) if isinstance(ring, list) else 'N/A'})")

    # Act 4 non-empty feature & table_rows guard
    act4 = data.get("act4", {})
    if len(act4) != 4:
        raise AssertionError(f"Expected 4 Act 4 presets, found {len(act4)}")
    for prompt_key, entry in act4.items():
        feats_a4 = entry.get("geojson", {}).get("features", [])
        rows_a4 = entry.get("table_rows", [])
        if len(feats_a4) == 0 or len(rows_a4) == 0:
            raise AssertionError(
                f"Act 4 preset '{prompt_key}' has empty output (features={len(feats_a4)}, table_rows={len(rows_a4)})"
            )

    print(f"VALID: {path} ({len(raw):,} bytes, schema_version=1, {len(a1_feats)} Act 1 union segs, {len(hubs)} hubs, {len(variants)} Act 3 zones, {len(act4)} Act 4 presets)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Export and validate sg_snapshot.json for static hosting.")
    parser.add_argument("--project", default=None, help="GCP project ID (defaults to GCP_PROJECT_ID from .env/env).")
    parser.add_argument("--out", default="", help="Output JSON path (default: web/snapshot/sg_snapshot.json).")
    parser.add_argument("--include-place-names", action="store_true", help="Retain place_name fields (default: stripped).")
    parser.add_argument("--redact-patterns-file", default="", help="Optional newline-separated regex file to neutralize matching route names.")
    parser.add_argument("--validate", default="", help="Validate an existing snapshot JSON file (stdlib only).")
    parser.add_argument("--allow-no-project-check", action="store_true", help="Allow --validate without a real GCP_PROJECT_ID.")
    args = parser.parse_args()

    if args.validate:
        val_path = pathlib.Path(args.validate).resolve()
        try:
            validate_snapshot(val_path, args.project, args.allow_no_project_check)
        except Exception as exc:
            print(f"VALIDATION FAILED: {exc}", file=sys.stderr)
            return 1
        return 0

    out_path = pathlib.Path(args.out).resolve() if args.out else DEFAULT_OUT
    export_snapshot(args.project or "", out_path, args.include_place_names, args.redact_patterns_file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
