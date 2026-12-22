"""Offline loader that populates the PostGIS `gazetteer` table from КАТОТТГ, OSM, and seed data.

Reads local files from `data/gazetteer/`. `load_gazetteer` stable-sorts rows by level and
code, so ties keep whatever order `_build_all_rows` appended them in.
"""

from __future__ import annotations

import csv
import gzip
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shapely import STRtree
from shapely.geometry import LineString, MultiPoint, Point, box, shape
from shapely.geometry.base import BaseGeometry
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from emap.db.models import GazetteerLevel
from emap.gazetteer.geometry import is_polygonal, polygon_centroid, rounded_point
from emap.gazetteer.normalize import canonical_forms, normalize_name, strip_street_type
from emap.gazetteer.river_banks import (
    RIVER_BANK_SOURCE,
    RiverCity,
    assemble_river_ways,
    build_derived_bank_rows,
    match_river_keywords,
)
from emap.gazetteer.seed import ALL_SEEDS

log = logging.getLogger(__name__)

# Alias kept around so older imports don't break.
_polygon_centroid = polygon_centroid

CATEGORY_TO_LEVEL: dict[str, GazetteerLevel] = {
    "O": GazetteerLevel.OBLAST,
    "P": GazetteerLevel.RAION,
    "H": GazetteerLevel.HROMADA,
    "K": GazetteerLevel.SETTLEMENT,
    "M": GazetteerLevel.SETTLEMENT,
    "T": GazetteerLevel.SETTLEMENT,
    "C": GazetteerLevel.SETTLEMENT,
    "X": GazetteerLevel.SETTLEMENT,
    "B": GazetteerLevel.CITY_DISTRICT,
}

_OSM_TYPE_MAP = {"R": "relation", "W": "way", "N": "node"}
_NAME_TAG_KEYS = (
    "name",
    "name:uk",
    "name:ru",
    "name:en",
    "alt_name",
    "alt_name:uk",
    "alt_name:ru",
    "old_name",
    "old_name:uk",
    "old_name:ru",
    "loc_name",
    "loc_name:uk",
    "short_name",
    "official_name",
)
_SUBURB_PLACES = frozenset({"suburb", "quarter", "neighbourhood", "borough"})
_SETTLEMENT_PLACES = frozenset({"city", "town", "village", "hamlet"})
_STREET_HIGHWAYS = frozenset(
    {
        "residential",
        "living_street",
        "pedestrian",
        "unclassified",
        "tertiary",
        "tertiary_link",
        "secondary",
        "secondary_link",
        "primary",
        "primary_link",
        "trunk",
        "trunk_link",
        "service",
        "road",
    }
)
_LANDMARK_NAME_RE = re.compile(
    r"(?:фабрик|завод|термінал|нової\s+пошт|нова\s+пошта|технопарк|технологічн|"
    r"вокзал|аеропорт|метро|тец|гес|аес|електростанці|підстанці|міст\b|мост\b|"
    r"комбінат|депо|порт\b|нафтобаз|елеватор|тютюнов|british\s+american)",
    re.IGNORECASE,
)

# Insert parents ahead of children so we can wire up parent_id right after inserting.
_LEVEL_ORDER = {
    "oblast": 0,
    "raion": 1,
    "hromada": 2,
    "settlement": 3,
    "city_district": 4,
    "landmark": 5,
    "street": 6,
    "water": 7,
    "foreign": 8,
}


@dataclass
class LoadedRow:
    katottg_code: str | None
    katottg_category: str | None
    osm_type: str | None
    osm_id: int | None
    level: str
    name: str
    alt_names: list[str] = field(default_factory=list)
    parent_katottg_code: str | None = None
    oblast_code: str | None = None
    parent_names_norm: list[str] = field(default_factory=list)
    population: int | None = None
    centroid: Point | None = None
    geometry: BaseGeometry | None = None
    source: str = "katottg+osm"
    # Scratch key for OSM-only rows whose parent gets matched spatially.
    parent_temp_key: str | None = None


@dataclass
class OsmTagsRecord:
    names: list[str] = field(default_factory=list)
    population: int | None = None
    lon: float | None = None
    lat: float | None = None


@dataclass(slots=True)
class OsmExtraFeature:
    osm_type: str
    osm_id: int
    level: str
    name: str
    alt_names: list[str]
    population: int | None = None
    lon: float | None = None
    lat: float | None = None
    first_node_ref: int | None = None


@dataclass
class OsmScan:
    by_osm_key: dict[tuple[str, int], OsmTagsRecord] = field(default_factory=dict)
    by_katotth: dict[str, OsmTagsRecord] = field(default_factory=dict)
    settlement_nodes: list[OsmExtraFeature] = field(default_factory=list)
    extra_districts: list[OsmExtraFeature] = field(default_factory=list)
    extra_landmarks: list[OsmExtraFeature] = field(default_factory=list)
    extra_streets: list[OsmExtraFeature] = field(default_factory=list)
    river_ways_by_kw: dict[str, list[LineString]] = field(default_factory=dict)


@dataclass(slots=True)
class _StreetAccum:
    city_parent: LoadedRow
    oblast_parent: LoadedRow | None
    first_osm_id: int
    name_counts: dict[str, int] = field(default_factory=dict)
    alt_names: set[str] = field(default_factory=set)
    coords: list[tuple[float, float]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class LoadStats:
    total_rows: int
    by_level: dict[str, int]
    katottg_rows: int
    with_polygons: int
    osm_enriched: int
    osm_extra_districts: int
    osm_extra_landmarks: int
    seed_rows: int
    osm_extra_streets: int = 0
    derived_river_banks: int = 0


def _extract_names_from_tags(tags: Any) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for key in _NAME_TAG_KEYS:
        val = tags.get(key)
        if not val:
            continue
        for part in str(val).split(";"):
            clean = part.strip()
            if clean and clean not in seen:
                seen.add(clean)
                names.append(clean)
    return names


def _parse_population(raw: Any) -> int | None:
    if not raw:
        return None
    digits = re.sub(r"[^\d]", "", str(raw))
    if not digits:
        return None
    try:
        val = int(digits)
        return val if 0 < val < 50_000_000 else None
    except ValueError:
        return None


def _is_notable_landmark(tags: Any, name: str) -> bool:
    if tags.get("station") == "subway":
        return True
    if tags.get("railway") in ("station", "halt") and tags.get("station") != "miniature":
        return True
    if tags.get("aeroway") in ("aerodrome", "airport"):
        return True
    if tags.get("man_made") == "bridge" and name:
        return True
    if tags.get("power") in ("plant", "substation") and name:
        return True
    if tags.get("industrial") or tags.get("landuse") == "industrial":
        return bool(name)
    return bool(name and _LANDMARK_NAME_RE.search(name))


def _merge_alt_names(row: LoadedRow, names: Iterable[str]) -> None:
    existing = set(row.alt_names) | {row.name}
    for n in names:
        if n not in existing:
            row.alt_names.append(n)
            existing.add(n)


def _row_forms(row: LoadedRow) -> set[str]:
    return set(canonical_forms(row.name, row.level, row.alt_names))


def _child_parent_names(parent: LoadedRow) -> set[str]:
    """Collect the `parent_names_norm` entries for any row sitting inside ``parent``."""
    return _row_forms(parent) | set(parent.parent_names_norm)


def read_katottg_csv(path: Path) -> list[LoadedRow]:
    rows: list[LoadedRow] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for rec in reader:
            code = (rec.get("code") or "").strip()
            cat = (rec.get("category") or "").strip().upper()
            if not code or cat not in CATEGORY_TO_LEVEL:
                continue
            level = CATEGORY_TO_LEVEL[cat].value
            raw_name = (rec.get("name") or "").strip()
            full_name = (rec.get("full_name") or "").strip()

            if cat in ("O", "P", "H") and full_name:
                display_name = full_name
            elif cat == "B":
                display_name = (
                    raw_name if raw_name.lower().endswith("район") else f"{raw_name} район"
                )
            else:
                display_name = raw_name or full_name

            alts: list[str] = []
            for extra in (raw_name, full_name):
                if extra and extra != display_name and extra not in alts:
                    alts.append(extra)

            lat_s = (rec.get("lat") or "").strip()
            lon_s = (rec.get("lon") or "").strip()
            pt: Point | None = None
            if lat_s and lon_s:
                try:
                    pt = Point(float(lon_s), float(lat_s))
                except ValueError:
                    pt = None

            raw_osm_type = (rec.get("osm_type") or "").strip().upper()
            raw_osm_id = (rec.get("osm_id") or "").strip()
            osm_type = _OSM_TYPE_MAP.get(raw_osm_type)
            osm_id = int(raw_osm_id) if raw_osm_id.isdigit() else None

            region_code = (rec.get("region_code") or "").strip() or (
                code if cat in ("O", "K") else None
            )
            parent_code = (rec.get("parent_code") or "").strip() or None

            rows.append(
                LoadedRow(
                    katottg_code=code,
                    katottg_category=cat,
                    osm_type=osm_type,
                    osm_id=osm_id,
                    level=level,
                    name=display_name,
                    alt_names=alts,
                    parent_katottg_code=parent_code,
                    oblast_code=region_code,
                    centroid=pt,
                    geometry=pt,
                    source="katottg+osm" if osm_id else "katottg",
                )
            )
    return rows


def read_boundaries_geojson(path: Path) -> dict[str, BaseGeometry]:
    """Load boundary polygons keyed by КАТОТТГ code from a `.geojson` or `.geojson.gz` file."""
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as f:
        fc = json.load(f)

    geoms: dict[str, BaseGeometry] = {}
    for feat in fc.get("features", []):
        props = feat.get("properties") or {}
        code = (props.get("code") or props.get("katottg_code") or "").strip()
        geom_raw = feat.get("geometry")
        if not code or not geom_raw:
            continue
        geom = shape(geom_raw)
        if geom.is_empty:
            continue
        level = props.get("level")
        # Simplify a bit so PostGIS queries stay snappy and GeoJSON payloads don't bloat.
        tol = 0.0008 if level == 1 else (0.0004 if level == 2 else 0.0002)
        simplified = geom.simplify(tol, preserve_topology=True)
        geoms[code] = simplified if not simplified.is_empty else geom
    return geoms


def _middle_node_ref(way: Any) -> int:
    return int(way.nodes[len(way.nodes) // 2].ref)


def _osm_feature(
    osm_type: str,
    osm_id: int,
    level: GazetteerLevel,
    name: str,
    names: list[str],
    *,
    population: int | None = None,
    lon: float | None = None,
    lat: float | None = None,
    node_ref: int | None = None,
) -> OsmExtraFeature:
    return OsmExtraFeature(
        osm_type=osm_type,
        osm_id=osm_id,
        level=level.value,
        name=name,
        alt_names=[x for x in names if x != name],
        population=population,
        lon=lon,
        lat=lat,
        first_node_ref=node_ref,
    )


def scan_osm_pbf(pbf_path: Path, target_osm_keys: set[tuple[str, int]]) -> OsmScan:
    """Stream through the OSM PBF in two passes: first tagged objects, then the node coords
    needed by ways.
    """
    import osmium

    scan = OsmScan()
    raw_river_ways: list[tuple[set[str], list[int]]] = []
    needed_node_ids: set[int] = set()

    def pick_display_name(tags: Any, names: list[str]) -> str:
        return str(tags.get("name:uk") or tags.get("name") or (names[0] if names else "")).strip()

    def _record_target(
        osm_type: str,
        osm_id: int,
        tags: Any,
        lon: float | None = None,
        lat: float | None = None,
    ) -> None:
        names = _extract_names_from_tags(tags)
        pop = _parse_population(tags.get("population"))
        rec = OsmTagsRecord(names=names, population=pop, lon=lon, lat=lat)
        if (osm_type, osm_id) in target_osm_keys:
            scan.by_osm_key[(osm_type, osm_id)] = rec
        kcode = tags.get("katotth")
        if kcode:
            scan.by_katotth[str(kcode).strip()] = rec

    log.info("OSM Pass 1: scanning named/tagged entities in %s", pbf_path)
    fp1 = osmium.FileProcessor(str(pbf_path)).with_filter(
        osmium.filter.KeyFilter("name", "name:uk", "katotth", "place", "population")
    )
    for obj in fp1:
        if isinstance(obj, osmium.osm.Node):
            tags = obj.tags
            lon = obj.location.lon if obj.location.valid() else None
            lat = obj.location.lat if obj.location.valid() else None
            if ("node", obj.id) in target_osm_keys or "katotth" in tags:
                _record_target("node", obj.id, tags, lon, lat)
            if lon is None or lat is None:
                continue

            place = tags.get("place")
            if place in _SETTLEMENT_PLACES:
                names = _extract_names_from_tags(tags)
                disp = pick_display_name(tags, names)
                if disp:
                    scan.settlement_nodes.append(
                        _osm_feature(
                            "node",
                            obj.id,
                            GazetteerLevel.SETTLEMENT,
                            disp,
                            names,
                            population=_parse_population(tags.get("population")),
                            lon=lon,
                            lat=lat,
                        )
                    )
            elif place in _SUBURB_PLACES:
                names = _extract_names_from_tags(tags)
                disp = pick_display_name(tags, names)
                if disp:
                    scan.extra_districts.append(
                        _osm_feature(
                            "node",
                            obj.id,
                            GazetteerLevel.CITY_DISTRICT,
                            disp,
                            names,
                            population=_parse_population(tags.get("population")),
                            lon=lon,
                            lat=lat,
                        )
                    )
            elif "name" in tags or "name:uk" in tags:
                names = _extract_names_from_tags(tags)
                disp = pick_display_name(tags, names)
                if disp and _is_notable_landmark(tags, disp):
                    scan.extra_landmarks.append(
                        _osm_feature(
                            "node", obj.id, GazetteerLevel.LANDMARK, disp, names, lon=lon, lat=lat
                        )
                    )
        elif isinstance(obj, osmium.osm.Way):
            tags = obj.tags
            if ("way", obj.id) in target_osm_keys or "katotth" in tags:
                _record_target("way", obj.id, tags)

            if tags.get("waterway") == "river" and len(obj.nodes) >= 2:
                matched_rivers = match_river_keywords(tags)
                if matched_rivers:
                    refs = [int(n.ref) for n in obj.nodes]
                    raw_river_ways.append((matched_rivers, refs))
                    needed_node_ids.update(refs)

            place = tags.get("place")
            if place in _SUBURB_PLACES and len(obj.nodes) > 0:
                names = _extract_names_from_tags(tags)
                disp = pick_display_name(tags, names)
                if disp:
                    ref = _middle_node_ref(obj)
                    needed_node_ids.add(ref)
                    scan.extra_districts.append(
                        _osm_feature(
                            "way",
                            obj.id,
                            GazetteerLevel.CITY_DISTRICT,
                            disp,
                            names,
                            population=_parse_population(tags.get("population")),
                            node_ref=ref,
                        )
                    )
            elif ("name" in tags or "name:uk" in tags) and len(obj.nodes) > 0:
                names = _extract_names_from_tags(tags)
                disp = pick_display_name(tags, names)
                if disp and _is_notable_landmark(tags, disp):
                    ref = _middle_node_ref(obj)
                    needed_node_ids.add(ref)
                    scan.extra_landmarks.append(
                        _osm_feature(
                            "way", obj.id, GazetteerLevel.LANDMARK, disp, names, node_ref=ref
                        )
                    )
                elif disp and len(disp) >= 3 and tags.get("highway") in _STREET_HIGHWAYS:
                    ref = _middle_node_ref(obj)
                    needed_node_ids.add(ref)
                    scan.extra_streets.append(
                        _osm_feature(
                            "way", obj.id, GazetteerLevel.STREET, disp, names, node_ref=ref
                        )
                    )
        elif isinstance(obj, osmium.osm.Relation) and (
            ("relation", obj.id) in target_osm_keys or "katotth" in obj.tags
        ):
            _record_target("relation", obj.id, obj.tags)

    if needed_node_ids:
        log.info("OSM Pass 2: resolving %d node refs for way features", len(needed_node_ids))
        node_coords: dict[int, tuple[float, float]] = {}
        fp2 = osmium.FileProcessor(str(pbf_path), osmium.osm.NODE).with_filter(
            osmium.filter.IdFilter(needed_node_ids)
        )
        for obj in fp2:
            if isinstance(obj, osmium.osm.Node) and obj.location.valid():
                node_coords[obj.id] = (obj.location.lon, obj.location.lat)
        for feat in (*scan.extra_districts, *scan.extra_landmarks, *scan.extra_streets):
            if feat.lon is None and feat.first_node_ref in node_coords:
                feat.lon, feat.lat = node_coords[feat.first_node_ref]
        scan.river_ways_by_kw = assemble_river_ways(raw_river_ways, node_coords)

    return scan


def _attach_polygons(by_code: dict[str, LoadedRow], polygons: dict[str, BaseGeometry]) -> int:
    attached = 0
    for code, geom in polygons.items():
        row = by_code.get(code)
        if row is not None:
            row.geometry = geom
            if is_polygonal(geom) or row.centroid is None:
                row.centroid = polygon_centroid(geom)
            attached += 1
    return attached


def _nearest_osm_settlement(
    candidates: list[OsmExtraFeature], centroid: Point
) -> OsmExtraFeature | None:
    best_sn: OsmExtraFeature | None = None
    best_d = 0.15  # roughly 15 km in Manhattan degrees
    for sn in candidates:
        if sn.lon is None or sn.lat is None:
            continue
        d = abs(sn.lon - centroid.x) + abs(sn.lat - centroid.y)
        if d < best_d:
            best_d = d
            best_sn = sn
    return best_sn


def _enrich_from_osm(rows: list[LoadedRow], osm: OsmScan) -> int:
    """
    Pull OSM alt names, population, and coordinates into КАТОТТГ rows; returns how many matched.
    """
    osm_settle_by_name: dict[str, list[OsmExtraFeature]] = {}
    for sn in osm.settlement_nodes:
        key = normalize_name(sn.name)
        if key:
            osm_settle_by_name.setdefault(key, []).append(sn)

    enriched = 0
    for r in rows:
        rec: OsmTagsRecord | None = None
        if r.katottg_code and r.katottg_code in osm.by_katotth:
            rec = osm.by_katotth[r.katottg_code]
        elif r.osm_type and r.osm_id and (r.osm_type, r.osm_id) in osm.by_osm_key:
            rec = osm.by_osm_key[(r.osm_type, r.osm_id)]

        if rec is not None:
            enriched += 1
            _merge_alt_names(r, rec.names)
            if rec.population is not None:
                r.population = rec.population
            if r.centroid is None and rec.lon is not None and rec.lat is not None:
                r.centroid = Point(rec.lon, rec.lat)
                if r.geometry is None:
                    r.geometry = r.centroid

        # For settlements, also grab population/names from a nearby OSM place node with the same
        # name.
        if r.level == GazetteerLevel.SETTLEMENT.value and r.centroid is not None:
            best_sn = _nearest_osm_settlement(
                osm_settle_by_name.get(normalize_name(r.name), []), r.centroid
            )
            if best_sn is not None:
                if r.population is None and best_sn.population is not None:
                    r.population = best_sn.population
                if best_sn.lon is not None and best_sn.lat is not None:
                    sn_pt = rounded_point(best_sn.lon, best_sn.lat)
                    if (
                        r.geometry is None
                        or not is_polygonal(r.geometry)
                        or r.geometry.contains(sn_pt)
                    ):
                        r.centroid = sn_pt
                _merge_alt_names(r, [best_sn.name, *best_sn.alt_names])
    return enriched


def _fill_from_children_hull(rows: list[LoadedRow]) -> None:
    """For rows missing coordinates, build a convex hull from their children's centroids."""
    children_by_parent: dict[str, list[LoadedRow]] = {}
    for r in rows:
        if r.parent_katottg_code:
            children_by_parent.setdefault(r.parent_katottg_code, []).append(r)

    for r in rows:
        if r.centroid is None and r.katottg_code:
            child_pts = [
                c.centroid for c in children_by_parent.get(r.katottg_code, []) if c.centroid
            ]
            if child_pts:
                hull = MultiPoint(child_pts).convex_hull
                c_pt = hull.centroid
                r.centroid = rounded_point(c_pt.x, c_pt.y)
                r.geometry = hull if is_polygonal(hull) else r.centroid


def _fill_from_ancestors(rows: list[LoadedRow], by_code: dict[str, LoadedRow]) -> None:
    """For anything still missing coordinates, inherit the nearest located ancestor's centroid."""
    for r in rows:
        if r.centroid is None:
            cur = r.parent_katottg_code
            while cur and cur in by_code:
                parent_row = by_code[cur]
                if parent_row.centroid is not None:
                    r.centroid = parent_row.centroid
                    if r.geometry is None:
                        r.geometry = parent_row.centroid
                    break
                cur = parent_row.parent_katottg_code


def _set_parent_names(rows: list[LoadedRow], by_code: dict[str, LoadedRow]) -> None:
    for r in rows:
        pnames: set[str] = set()
        cur = r.parent_katottg_code
        hops = 0
        while cur and cur in by_code and hops < 6:
            p = by_code[cur]
            pnames.update(canonical_forms(p.name, p.level, p.alt_names))
            cur = p.parent_katottg_code
            hops += 1
        r.parent_names_norm = sorted(pnames)


class _SpatialParents:
    """Spatial index to look up which city and oblast polygons contain a point."""

    def __init__(self, rows: list[LoadedRow], by_code: dict[str, LoadedRow]) -> None:
        self._by_code = by_code
        self._city_rows = [
            r
            for r in rows
            if r.level == GazetteerLevel.SETTLEMENT.value
            and r.katottg_category in ("K", "M", "T", "X")
            and r.geometry is not None
            and is_polygonal(r.geometry)
        ]
        city_geoms = [r.geometry for r in self._city_rows if r.geometry is not None]
        self._city_tree = STRtree(city_geoms) if city_geoms else None

        self._oblast_rows = [
            r
            for r in rows
            if r.katottg_category in ("O", "K")
            and r.geometry is not None
            and is_polygonal(r.geometry)
        ]
        oblast_geoms = [r.geometry for r in self._oblast_rows if r.geometry is not None]
        self._oblast_tree = STRtree(oblast_geoms) if oblast_geoms else None

    def find(self, pt: Point) -> tuple[LoadedRow | None, LoadedRow | None]:
        city_match: LoadedRow | None = None
        oblast_match: LoadedRow | None = None
        if self._city_tree is not None:
            for idx in self._city_tree.query(pt, predicate="intersects"):
                cand = self._city_rows[int(idx)]
                # If city polygons overlap, go with the bigger city.
                if city_match is None or (cand.population or 0) > (city_match.population or 0):
                    city_match = cand
        if city_match is not None and city_match.oblast_code in self._by_code:
            oblast_match = self._by_code[city_match.oblast_code]
        elif self._oblast_tree is not None:
            for idx in self._oblast_tree.query(pt, predicate="intersects"):
                oblast_match = self._oblast_rows[int(idx)]
                break
        return city_match, oblast_match


def _add_osm_districts(
    rows: list[LoadedRow], features: list[OsmExtraFeature], parents: _SpatialParents
) -> int:
    """Add OSM microdistricts inside known cities, folding aliases into official districts when they
    overlap.
    """
    existing_districts: dict[tuple[str | None, str], LoadedRow] = {}
    for r in rows:
        if r.level == GazetteerLevel.CITY_DISTRICT.value:
            for form in canonical_forms(r.name, r.level, r.alt_names):
                existing_districts[(r.oblast_code, form)] = r

    added = 0
    seen: set[tuple[str | None, str]] = set()
    for feat in features:
        if feat.lon is None or feat.lat is None:
            continue
        pt = rounded_point(feat.lon, feat.lat)
        city_parent, oblast_parent = parents.find(pt)
        if city_parent is None:
            continue
        obl_code = oblast_parent.katottg_code if oblast_parent else city_parent.oblast_code
        norm = normalize_name(feat.name)
        if not norm:
            continue
        if (obl_code, norm) in existing_districts:
            _merge_alt_names(existing_districts[(obl_code, norm)], [feat.name, *feat.alt_names])
            continue
        dedup_key = (city_parent.katottg_code, norm)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        rows.append(
            LoadedRow(
                katottg_code=None,
                katottg_category=None,
                osm_type=feat.osm_type,
                osm_id=feat.osm_id,
                level=GazetteerLevel.CITY_DISTRICT.value,
                name=feat.name,
                alt_names=feat.alt_names,
                parent_katottg_code=city_parent.katottg_code,
                oblast_code=obl_code,
                parent_names_norm=sorted(_child_parent_names(city_parent)),
                population=feat.population,
                centroid=pt,
                geometry=pt,
                source="osm",
            )
        )
        added += 1
    return added


def _add_osm_landmarks(
    rows: list[LoadedRow], features: list[OsmExtraFeature], parents: _SpatialParents
) -> int:
    added = 0
    seen: set[tuple[str | None, str]] = set()
    for feat in features:
        if feat.lon is None or feat.lat is None:
            continue
        pt = rounded_point(feat.lon, feat.lat)
        city_parent, oblast_parent = parents.find(pt)
        if city_parent is None and oblast_parent is None:
            continue
        obl_code = (
            oblast_parent.katottg_code
            if oblast_parent
            else (city_parent.oblast_code if city_parent else None)
        )
        norm = normalize_name(feat.name, strip_prefix=False)
        if not norm or len(norm) < 3:
            continue
        parent_code = city_parent.katottg_code if city_parent else obl_code
        dedup_key = (parent_code, norm)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        pnames: set[str] = set()
        if city_parent is not None:
            pnames = _child_parent_names(city_parent)
        elif oblast_parent is not None:
            pnames = _row_forms(oblast_parent)
        rows.append(
            LoadedRow(
                katottg_code=None,
                katottg_category=None,
                osm_type=feat.osm_type,
                osm_id=feat.osm_id,
                level=GazetteerLevel.LANDMARK.value,
                name=feat.name,
                alt_names=feat.alt_names,
                parent_katottg_code=parent_code,
                oblast_code=obl_code,
                parent_names_norm=sorted(pnames),
                centroid=pt,
                geometry=pt,
                source="osm",
            )
        )
        added += 1
    return added


def _add_osm_streets(
    rows: list[LoadedRow], features: list[OsmExtraFeature], parents: _SpatialParents
) -> int:
    """Collapse street segments into one row per (city, street), placed at the segment closest to
    the mean point.
    """
    street_groups: dict[tuple[str, str], _StreetAccum] = {}
    for feat in features:
        if feat.lon is None or feat.lat is None:
            continue
        pt = rounded_point(feat.lon, feat.lat)
        city_parent, oblast_parent = parents.find(pt)
        if city_parent is None or city_parent.katottg_code is None:
            continue
        raw_norm = normalize_name(feat.name, strip_prefix=False)
        street_key = strip_street_type(raw_norm) or raw_norm
        if not street_key or len(street_key) < 2:
            continue
        gkey = (city_parent.katottg_code, street_key)
        acc = street_groups.get(gkey)
        if acc is None:
            acc = _StreetAccum(
                city_parent=city_parent,
                oblast_parent=oblast_parent,
                first_osm_id=feat.osm_id,
            )
            street_groups[gkey] = acc
        acc.name_counts[feat.name] = acc.name_counts.get(feat.name, 0) + 1
        acc.alt_names.add(feat.name)
        acc.alt_names.update(feat.alt_names)
        acc.coords.append((pt.x, pt.y))

    added = 0
    for acc in street_groups.values():
        city_parent = acc.city_parent
        oblast_parent = acc.oblast_parent
        obl_code = oblast_parent.katottg_code if oblast_parent else city_parent.oblast_code
        disp_name = max(acc.name_counts.items(), key=lambda kv: (kv[1], len(kv[0])))[0]
        alts = sorted(n for n in acc.alt_names if n != disp_name)
        mean_lon = sum(x for x, _ in acc.coords) / len(acc.coords)
        mean_lat = sum(y for _, y in acc.coords) / len(acc.coords)
        best_lon, best_lat = min(
            acc.coords,
            key=lambda c: (c[0] - mean_lon) ** 2 + (c[1] - mean_lat) ** 2,
        )
        street_pt = rounded_point(best_lon, best_lat)
        rows.append(
            LoadedRow(
                katottg_code=None,
                katottg_category=None,
                osm_type="way",
                osm_id=acc.first_osm_id,
                level=GazetteerLevel.STREET.value,
                name=disp_name,
                alt_names=alts,
                parent_katottg_code=city_parent.katottg_code,
                oblast_code=obl_code,
                parent_names_norm=sorted(_child_parent_names(city_parent)),
                centroid=street_pt,
                geometry=street_pt,
                source="osm",
            )
        )
        added += 1
    return added


def _add_derived_river_banks(
    rows: list[LoadedRow], river_ways_by_kw: dict[str, list[LineString]]
) -> int:
    if not river_ways_by_kw:
        return 0

    official_bank_keys: set[tuple[str, str]] = set()
    for r in rows:
        if (
            r.level == GazetteerLevel.CITY_DISTRICT.value
            and r.katottg_category == "B"
            and r.geometry is not None
            and is_polygonal(r.geometry)
        ):
            alts_norm = _row_forms(r)
            for pn in r.parent_names_norm:
                if "лівий берег" in alts_norm:
                    official_bank_keys.add((pn, "left"))
                if "правий берег" in alts_norm:
                    official_bank_keys.add((pn, "right"))

    cities: list[RiverCity] = []
    for r in rows:
        if (
            r.level == GazetteerLevel.SETTLEMENT.value
            and r.katottg_category in ("K", "M")
            and r.katottg_code is not None
            and r.geometry is not None
            and is_polygonal(r.geometry)
        ):
            cities.append(
                RiverCity(
                    katottg_code=r.katottg_code,
                    name=r.name,
                    name_norm=normalize_name(r.name),
                    alt_names=r.alt_names,
                    oblast_code=r.oblast_code,
                    parent_names_norm=r.parent_names_norm,
                    population=r.population or 0,
                    geometry=r.geometry,
                )
            )

    urban_points_by_code: dict[str, list[tuple[float, float]]] = {}
    for r in rows:
        if (
            r.level in (GazetteerLevel.STREET.value, GazetteerLevel.LANDMARK.value)
            and r.parent_katottg_code is not None
            and r.centroid is not None
        ):
            urban_points_by_code.setdefault(r.parent_katottg_code, []).append(
                (r.centroid.x, r.centroid.y)
            )

    bank_rows = build_derived_bank_rows(
        cities,
        river_ways_by_kw,
        existing_official_bank_keys=official_bank_keys,
        urban_points_by_city_code=urban_points_by_code,
    )
    for d in bank_rows:
        rows.append(
            LoadedRow(
                katottg_code=None,
                katottg_category=None,
                osm_type=None,
                osm_id=None,
                level=GazetteerLevel.CITY_DISTRICT.value,
                name=d.name,
                alt_names=d.alt_names,
                parent_katottg_code=d.city_katottg_code,
                oblast_code=d.oblast_code,
                parent_names_norm=d.parent_names_norm,
                centroid=d.centroid,
                geometry=d.geometry,
                source=RIVER_BANK_SOURCE,
            )
        )
    return len(bank_rows)


def _add_seeds(rows: list[LoadedRow]) -> int:
    for s in ALL_SEEDS:
        pt = Point(s.lon, s.lat)
        seed_geom: BaseGeometry = box(*s.bbox) if s.bbox else pt
        rows.append(
            LoadedRow(
                katottg_code=None,
                katottg_category=None,
                osm_type=None,
                osm_id=None,
                level=s.level,
                name=s.name,
                alt_names=list(s.alt_names),
                population=s.population,
                centroid=pt,
                geometry=seed_geom,
                source="seed",
            )
        )
    return len(ALL_SEEDS)


def _build_all_rows(
    katottg_path: Path,
    boundaries_path: Path | None,
    osm_pbf_path: Path | None,
) -> tuple[list[LoadedRow], dict[str, int]]:
    rows = read_katottg_csv(katottg_path)
    by_code: dict[str, LoadedRow] = {r.katottg_code: r for r in rows if r.katottg_code}
    log.info("Loaded %d КАТОТТГ rows from %s", len(rows), katottg_path)

    polygons = read_boundaries_geojson(boundaries_path) if boundaries_path else {}
    with_poly = _attach_polygons(by_code, polygons)
    log.info("Attached %d boundary polygons", with_poly)

    osm = OsmScan()
    osm_enriched = 0
    if osm_pbf_path is not None and osm_pbf_path.exists():
        target_keys = {
            (r.osm_type, r.osm_id) for r in rows if r.osm_type is not None and r.osm_id is not None
        }
        osm = scan_osm_pbf(osm_pbf_path, target_keys)
        osm_enriched = _enrich_from_osm(rows, osm)

    _fill_from_children_hull(rows)
    _fill_from_ancestors(rows, by_code)
    _set_parent_names(rows, by_code)

    parents = _SpatialParents(rows, by_code)
    added_districts = _add_osm_districts(rows, osm.extra_districts, parents)
    added_landmarks = _add_osm_landmarks(rows, osm.extra_landmarks, parents)
    added_streets = _add_osm_streets(rows, osm.extra_streets, parents)
    derived_river_banks = _add_derived_river_banks(rows, osm.river_ways_by_kw)
    seed_count = _add_seeds(rows)

    valid_rows = [r for r in rows if r.centroid is not None and r.geometry is not None]
    meta = {
        "katottg_rows": len(by_code),
        "with_polygons": with_poly,
        "osm_enriched": osm_enriched,
        "osm_extra_districts": added_districts,
        "osm_extra_landmarks": added_landmarks,
        "osm_extra_streets": added_streets,
        "derived_river_banks": derived_river_banks,
        "seed_rows": seed_count,
    }
    return valid_rows, meta


_INSERT_SQL = sql_text(
    """
    INSERT INTO gazetteer (
        katottg_code,
        katottg_category,
        osm_type,
        osm_id,
        level,
        name,
        name_norm,
        alt_names,
        alt_names_norm,
        oblast_code,
        parent_names_norm,
        population,
        centroid,
        geometry,
        source
    ) VALUES (
        :katottg_code,
        :katottg_category,
        :osm_type,
        :osm_id,
        :level,
        :name,
        :name_norm,
        :alt_names,
        :alt_names_norm,
        :oblast_code,
        :parent_names_norm,
        :population,
        ST_SetSRID(ST_GeomFromWKB(:centroid_wkb), 4326),
        ST_SetSRID(ST_GeomFromWKB(:geometry_wkb), 4326),
        :source
    )
    """
)


def _insert_params(r: LoadedRow, centroid: Point, geometry: BaseGeometry) -> dict[str, Any]:
    name_norm = normalize_name(r.name)
    if not name_norm:
        name_norm = normalize_name(r.name, strip_prefix=False)
    return {
        "katottg_code": r.katottg_code,
        "katottg_category": r.katottg_category,
        "osm_type": r.osm_type,
        "osm_id": r.osm_id,
        "level": r.level,
        "name": r.name,
        "name_norm": name_norm,
        "alt_names": r.alt_names,
        "alt_names_norm": canonical_forms(r.name, r.level, r.alt_names),
        "oblast_code": r.oblast_code,
        "parent_names_norm": r.parent_names_norm,
        "population": r.population,
        "centroid_wkb": centroid.wkb,
        "geometry_wkb": geometry.wkb,
        "source": r.source,
    }


async def _link_parents_by_code(conn: AsyncConnection, rows: list[LoadedRow]) -> None:
    parent_pairs = [
        (r.katottg_code, r.parent_katottg_code)
        for r in rows
        if r.katottg_code and r.parent_katottg_code
    ]
    if not parent_pairs:
        return
    await conn.execute(
        sql_text(
            """
            UPDATE gazetteer AS child
            SET parent_id = parent.id
            FROM (
                SELECT unnest(CAST(:child_codes AS text[])) AS c_code,
                       unnest(CAST(:parent_codes AS text[])) AS p_code
            ) AS m
            JOIN gazetteer AS parent ON parent.katottg_code = m.p_code
            WHERE child.katottg_code = m.c_code
            """
        ),
        {
            "child_codes": [c for c, _ in parent_pairs],
            "parent_codes": [p for _, p in parent_pairs],
        },
    )


async def _link_parents_by_osm(conn: AsyncConnection, rows: list[LoadedRow]) -> None:
    """
    Link OSM-only rows (districts, landmarks, streets) to their parents using (osm_type, osm_id).
    """
    osm_parent_pairs = [
        (r.osm_type, r.osm_id, r.parent_katottg_code)
        for r in rows
        if r.katottg_code is None
        and r.osm_type is not None
        and r.osm_id is not None
        and r.parent_katottg_code is not None
    ]
    for start in range(0, len(osm_parent_pairs), 5000):
        pair_chunk = osm_parent_pairs[start : start + 5000]
        await conn.execute(
            sql_text(
                """
                UPDATE gazetteer AS child
                SET parent_id = parent.id
                FROM (
                    SELECT unnest(CAST(:otypes AS text[])) AS otype,
                           unnest(CAST(:oids AS bigint[])) AS oid,
                           unnest(CAST(:pcodes AS text[])) AS pcode
                ) AS m
                JOIN gazetteer AS parent ON parent.katottg_code = m.pcode
                WHERE child.katottg_code IS NULL
                  AND child.osm_type = m.otype
                  AND child.osm_id = m.oid
                """
            ),
            {
                "otypes": [t for t, _, _ in pair_chunk],
                "oids": [i for _, i, _ in pair_chunk],
                "pcodes": [p for _, _, p in pair_chunk],
            },
        )


async def _link_parents_for_banks(conn: AsyncConnection, rows: list[LoadedRow]) -> None:
    """Link derived river-bank rows to their parent cities using (name_norm, parent code)."""
    bank_parent_pairs = [
        (normalize_name(r.name), r.parent_katottg_code)
        for r in rows
        if r.source == RIVER_BANK_SOURCE and r.parent_katottg_code is not None
    ]
    if not bank_parent_pairs:
        return
    await conn.execute(
        sql_text(
            """
            UPDATE gazetteer AS child
            SET parent_id = parent.id
            FROM (
                SELECT unnest(CAST(:names AS text[])) AS bname,
                       unnest(CAST(:pcodes AS text[])) AS pcode
            ) AS m
            JOIN gazetteer AS parent ON parent.katottg_code = m.pcode
            WHERE child.source = :src
              AND child.name_norm = m.bname
            """
        ),
        {
            "names": [n for n, _ in bank_parent_pairs],
            "pcodes": [p for _, p in bank_parent_pairs],
            "src": RIVER_BANK_SOURCE,
        },
    )


async def load_gazetteer(
    engine: AsyncEngine,
    *,
    katottg_path: Path,
    boundaries_path: Path | None = None,
    osm_pbf_path: Path | None = None,
) -> LoadStats:
    """Truncate and reload the entire `gazetteer` table in a single transaction."""
    rows, meta = _build_all_rows(katottg_path, boundaries_path, osm_pbf_path)
    rows.sort(key=lambda r: (_LEVEL_ORDER.get(r.level, 9), r.katottg_code or ""))

    by_level: dict[str, int] = {}
    batch_size = 1000

    async with engine.begin() as conn:
        await conn.execute(sql_text("TRUNCATE TABLE gazetteer RESTART IDENTITY"))

        for start in range(0, len(rows), batch_size):
            chunk = rows[start : start + batch_size]
            params: list[dict[str, Any]] = []
            for r in chunk:
                if r.centroid is None or r.geometry is None:
                    continue
                by_level[r.level] = by_level.get(r.level, 0) + 1
                params.append(_insert_params(r, r.centroid, r.geometry))
            await conn.execute(_INSERT_SQL, params)

        await _link_parents_by_code(conn, rows)
        await _link_parents_by_osm(conn, rows)
        await _link_parents_for_banks(conn, rows)

        await conn.execute(sql_text("ANALYZE gazetteer"))

    return LoadStats(
        total_rows=len(rows),
        by_level=by_level,
        katottg_rows=meta["katottg_rows"],
        with_polygons=meta["with_polygons"],
        osm_enriched=meta["osm_enriched"],
        osm_extra_districts=meta["osm_extra_districts"],
        osm_extra_landmarks=meta["osm_extra_landmarks"],
        osm_extra_streets=meta["osm_extra_streets"],
        derived_river_banks=meta["derived_river_banks"],
        seed_rows=meta["seed_rows"],
    )
