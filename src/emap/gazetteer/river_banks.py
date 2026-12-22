"""Build Left Bank / Right Bank polygons for cities split by a river.

OSM river ways are oriented downstream, so the sign of the cross product against the
nearest river segment tells us which side a piece is on: positive = left bank, negative = right.
"""

from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from shapely import wkb
from shapely.geometry import LineString, MultiLineString, MultiPolygon, Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import linemerge, nearest_points, polygonize, unary_union
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncEngine

from emap.db.models import GazetteerLevel
from emap.gazetteer.geometry import is_polygonal, polygon_centroid, rounded_point
from emap.gazetteer.normalize import canonical_forms, normalize_name

log = logging.getLogger(__name__)

RIVER_BANK_SOURCE = "derived:river_bank"

LEFT_BANK_ALIASES: tuple[str, ...] = (
    "Лівий берег",
    "Лівобережжя",
    "Лівобережна частина",
    "Левый берег",
    "Левобережье",
    "Left bank",
)

RIGHT_BANK_ALIASES: tuple[str, ...] = (
    "Правий берег",
    "Правобережжя",
    "Правобережна частина",
    "Правый берег",
    "Правобережье",
    "Right bank",
)


@dataclass(frozen=True, slots=True)
class RiverCitySpec:
    city_norm: str
    river_keywords: tuple[str, ...]


# Cities where reports commonly refer to Left/Right bank.
RIVER_BANK_SPECS: tuple[RiverCitySpec, ...] = (
    RiverCitySpec("київ", ("дніпро", "днепр", "dnipro")),
    RiverCitySpec("дніпро", ("дніпро", "днепр", "dnipro")),
    RiverCitySpec("запоріжжя", ("дніпро", "днепр", "dnipro")),
    RiverCitySpec("кременчук", ("дніпро", "днепр", "dnipro")),
    RiverCitySpec("кам'янське", ("дніпро", "днепр", "dnipro")),
    RiverCitySpec("вінниця", ("південний буг", "южный буг", "southern bug")),
    RiverCitySpec("миколаїв", ("південний буг", "южный буг", "southern bug")),
    RiverCitySpec("полтава", ("ворскла", "vorskla")),
    RiverCitySpec("чернігів", ("десна", "desna")),
    RiverCitySpec("суми", ("псел", "пьол", "псьол", "psel")),
    RiverCitySpec("ужгород", ("уж", "uzh")),
    RiverCitySpec("біла церква", ("рось", "ros")),
    RiverCitySpec("маріуполь", ("кальміус", "кальмиус", "kalmius")),
)

ALL_RIVER_KEYWORDS: frozenset[str] = frozenset(
    kw for spec in RIVER_BANK_SPECS for kw in spec.river_keywords
)


class RiverCity(TypedDict):
    katottg_code: str
    name: str
    name_norm: str
    alt_names: list[str]
    oblast_code: str | None
    parent_names_norm: list[str]
    population: int
    geometry: BaseGeometry
    id: NotRequired[int]


@dataclass(frozen=True, slots=True)
class DerivedBankRow:
    city_katottg_code: str
    city_name: str
    bank: str  # "left" | "right"
    name: str
    alt_names: list[str]
    oblast_code: str | None
    parent_names_norm: list[str]
    centroid: Point
    geometry: BaseGeometry


def _urban_centroid(
    geom: BaseGeometry,
    city_urban_points: list[tuple[float, float]] | None,
) -> tuple[Point, int]:
    """Return the median of streets/landmarks inside ``geom`` along with how many matched.

    Official city polygons often include forests and floodplains that pull the geometric
    centroid away from populated areas, so taking the median of urban points keeps the pin
    where people actually live.
    """
    if not city_urban_points:
        return polygon_centroid(geom), 0
    inside = [(lon, lat) for lon, lat in city_urban_points if geom.contains(Point(lon, lat))]
    if len(inside) < 5:
        return polygon_centroid(geom), len(inside)
    med_lon = statistics.median(lon for lon, _ in inside)
    med_lat = statistics.median(lat for _, lat in inside)
    pt = Point(med_lon, med_lat)
    if not geom.contains(pt):
        pt, _ = nearest_points(geom, pt)
    return rounded_point(pt.x, pt.y), len(inside)


def _extend_line(line: LineString, ext_deg: float = 0.05) -> LineString:
    """Extend both ends of ``line`` so it cleanly cuts all the way through the city boundary."""
    coords = list(line.coords)
    if len(coords) < 2:
        return line
    x0, y0 = coords[0][0], coords[0][1]
    x1, y1 = coords[1][0], coords[1][1]
    d0 = math.hypot(x0 - x1, y0 - y1)
    if d0 > 0.0:
        coords[0] = (x0 + (x0 - x1) / d0 * ext_deg, y0 + (y0 - y1) / d0 * ext_deg)
    xa, ya = coords[-2][0], coords[-2][1]
    xb, yb = coords[-1][0], coords[-1][1]
    d1 = math.hypot(xb - xa, yb - ya)
    if d1 > 0.0:
        coords[-1] = (xb + (xb - xa) / d1 * ext_deg, yb + (yb - ya) / d1 * ext_deg)
    return LineString(coords)


def _side_of_directed_lines(pt: Point, directed_lines: list[LineString]) -> float:
    """Signed cross product against the closest segment (> 0 means left bank, < 0 means right)."""
    best_dist_sq = float("inf")
    best_cross = 0.0
    px, py = pt.x, pt.y
    for ln in directed_lines:
        coords = ln.coords
        for i in range(len(coords) - 1):
            ax, ay = coords[i][0], coords[i][1]
            bx, by = coords[i + 1][0], coords[i + 1][1]
            dx, dy = bx - ax, by - ay
            seg_len_sq = dx * dx + dy * dy
            if seg_len_sq == 0.0:
                continue
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
            proj_x = ax + t * dx
            proj_y = ay + t * dy
            dist_sq = (px - proj_x) ** 2 + (py - proj_y) ** 2
            if dist_sq < best_dist_sq:
                best_dist_sq = dist_sq
                best_cross = dx * (py - ay) - dy * (px - ax)
    return best_cross


def _clean_bank_geom(
    pieces: list[Polygon],
    *,
    simplify_tol: float,
) -> BaseGeometry | None:
    if not pieces:
        return None
    total = sum(p.area for p in pieces)
    # Filter out tiny topological slivers (< 0.5% of the bank's total area).
    kept = [p for p in pieces if p.area >= total * 0.005] or pieces
    merged = unary_union(kept)
    if not merged.is_valid:
        merged = merged.buffer(0)
    if merged.is_empty:
        return None
    if simplify_tol > 0.0:
        simplified = merged.simplify(simplify_tol, preserve_topology=True)
        if not simplified.is_empty and simplified.is_valid:
            merged = simplified
    if not is_polygonal(merged):
        return None
    return merged


def split_city_by_river(
    city_geom: BaseGeometry,
    river_ways: list[LineString],
    *,
    min_bank_ratio: float = 0.10,
    simplify_tol: float = 0.0002,
) -> tuple[BaseGeometry | None, BaseGeometry | None]:
    """Split ``city_geom`` into ``(left_bank, right_bank)`` using ``river_ways``.

    Returns ``(None, None)`` if either side ends up smaller than ``min_bank_ratio`` of the city.
    """
    if city_geom.is_empty or not is_polygonal(city_geom):
        return None, None
    if not city_geom.is_valid:
        city_geom = city_geom.buffer(0)
    if city_geom.is_empty or city_geom.area <= 0.0:
        return None, None

    buffered = city_geom.buffer(0.05)
    local_ways = [w for w in river_ways if w.intersects(buffered)]
    if not local_ways:
        return None, None

    merged = linemerge(local_ways, directed=True) if len(local_ways) > 1 else local_ways[0]
    channels: list[LineString] = (
        list(merged.geoms) if isinstance(merged, MultiLineString) else [merged]
    )
    crossing = [ch for ch in channels if ch.intersects(city_geom)]
    if not crossing:
        return None, None

    cut_lines: list[LineString] = []
    for ch in crossing:
        start_pt = Point(ch.coords[0])
        end_pt = Point(ch.coords[-1])
        if city_geom.contains(start_pt) or city_geom.contains(end_pt):
            cut_lines.append(_extend_line(ch, ext_deg=0.05))
        else:
            cut_lines.append(ch)

    if isinstance(city_geom, MultiPolygon):
        boundary = unary_union([p.boundary for p in city_geom.geoms])
    else:
        boundary = city_geom.boundary

    network = unary_union([boundary, *cut_lines])
    pieces = [
        poly
        for poly in polygonize(network)
        if not poly.is_empty and city_geom.contains(poly.representative_point())
    ]
    if len(pieces) < 2:
        return None, None

    left_pieces: list[Polygon] = []
    right_pieces: list[Polygon] = []
    for piece in pieces:
        side = _side_of_directed_lines(piece.representative_point(), crossing)
        if side > 0.0:
            left_pieces.append(piece)
        elif side < 0.0:
            right_pieces.append(piece)

    left_geom = _clean_bank_geom(left_pieces, simplify_tol=simplify_tol)
    right_geom = _clean_bank_geom(right_pieces, simplify_tol=simplify_tol)
    if left_geom is None or right_geom is None:
        return None, None

    city_area = city_geom.area
    if (left_geom.area / city_area) < min_bank_ratio or (
        right_geom.area / city_area
    ) < min_bank_ratio:
        return None, None

    return left_geom, right_geom


def match_river_keywords(tags: Any, keywords: frozenset[str] = ALL_RIVER_KEYWORDS) -> set[str]:
    """
    Find which river keywords match an OSM way's name tags (either full name or individual token).
    """
    names = [
        normalize_name(str(tags.get(k, "")))
        for k in ("name:uk", "name", "name:ru", "name:en")
        if tags.get(k)
    ]
    matched: set[str] = set()
    for name in names:
        if not name:
            continue
        tokens = set(name.split())
        for kw in keywords:
            if kw == name or (" " in kw and kw in name) or (kw in tokens):
                matched.add(kw)
    return matched


def assemble_river_ways(
    raw_ways: Iterable[tuple[set[str], list[int]]],
    node_coords: dict[int, tuple[float, float]],
) -> dict[str, list[LineString]]:
    """Turn ``(keywords, node_refs)`` pairs into LineStrings grouped by keyword."""
    by_kw: dict[str, list[LineString]] = {}
    for matched, refs in raw_ways:
        coords = [node_coords[r] for r in refs if r in node_coords]
        if len(coords) >= 2:
            line = LineString(coords)
            for kw in matched:
                by_kw.setdefault(kw, []).append(line)
    return by_kw


def load_river_ways_from_pbf(
    pbf_path: Path,
    keywords: frozenset[str] = ALL_RIVER_KEYWORDS,
) -> dict[str, list[LineString]]:
    """Load directed ``waterway=river`` LineStrings matching ``keywords`` from an OSM PBF,
    grouped by keyword.
    """
    import osmium

    needed_nodes: set[int] = set()
    raw_ways: list[tuple[set[str], list[int]]] = []

    fp1 = (
        osmium.FileProcessor(str(pbf_path))
        .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
        .with_filter(osmium.filter.TagFilter(("waterway", "river")))
    )
    for obj in fp1:
        if not isinstance(obj, osmium.osm.Way):
            continue
        matched = match_river_keywords(obj.tags, keywords)
        if not matched:
            continue
        refs = [int(n.ref) for n in obj.nodes]
        if len(refs) >= 2:
            raw_ways.append((matched, refs))
            needed_nodes.update(refs)

    if not raw_ways:
        return {}

    node_coords: dict[int, tuple[float, float]] = {}
    fp2 = (
        osmium.FileProcessor(str(pbf_path))
        .with_filter(osmium.filter.EntityFilter(osmium.osm.NODE))
        .with_filter(osmium.filter.IdFilter(needed_nodes))
    )
    for obj in fp2:
        if isinstance(obj, osmium.osm.Node) and obj.location.valid():
            node_coords[int(obj.id)] = (obj.location.lon, obj.location.lat)
    return assemble_river_ways(raw_ways, node_coords)


def build_derived_bank_rows(
    cities: list[RiverCity],
    river_ways_by_kw: dict[str, list[LineString]],
    *,
    existing_official_bank_keys: set[tuple[str, str]] | None = None,
    urban_points_by_city_code: dict[str, list[tuple[float, float]]] | None = None,
    min_urban_points_per_bank: int = 10,
    specs: tuple[RiverCitySpec, ...] = RIVER_BANK_SPECS,
) -> list[DerivedBankRow]:
    """Generate Left/Right bank rows for every city in ``specs`` that its river actually splits.

    ``existing_official_bank_keys`` lists ``(city_norm, "left"|"right")`` pairs already covered
    by official city districts so we don't duplicate them. ``urban_points_by_city_code`` holds
    street/landmark points per city, used to place centroids in populated areas and skip
    mostly empty banks.
    """
    skip_keys = existing_official_bank_keys or set()
    urban_map = urban_points_by_city_code or {}
    # Keep the biggest city for each normalized name.
    best_by_norm: dict[str, RiverCity] = {}
    for c in cities:
        if not is_polygonal(c["geometry"]):
            continue
        cnorm = c["name_norm"]
        prev = best_by_norm.get(cnorm)
        if prev is None or c["population"] > prev["population"]:
            best_by_norm[cnorm] = c

    out: list[DerivedBankRow] = []
    for spec in specs:
        city = best_by_norm.get(spec.city_norm)
        if city is None:
            continue
        ways: list[LineString] = []
        seen_ids: set[int] = set()
        for kw in spec.river_keywords:
            for ln in river_ways_by_kw.get(kw, ()):
                if id(ln) not in seen_ids:
                    seen_ids.add(id(ln))
                    ways.append(ln)
        if not ways:
            continue

        left_geom, right_geom = split_city_by_river(city["geometry"], ways)
        if left_geom is None or right_geom is None:
            continue

        city_name = city["name"]
        city_code = city["katottg_code"]
        city_urban_pts = urban_map.get(city_code)
        left_centroid, left_urban_cnt = _urban_centroid(left_geom, city_urban_pts)
        right_centroid, right_urban_cnt = _urban_centroid(right_geom, city_urban_pts)

        # If we have plenty of urban points and one bank barely has any, that side is probably
        # uninhabited, so skip it.
        if (
            city_urban_pts
            and len(city_urban_pts) >= min_urban_points_per_bank * 3
            and (
                left_urban_cnt < min_urban_points_per_bank
                or right_urban_cnt < min_urban_points_per_bank
            )
        ):
            continue

        city_pnames = set(
            canonical_forms(city_name, GazetteerLevel.SETTLEMENT.value, city["alt_names"])
        )
        city_pnames.update(city["parent_names_norm"])
        sorted_pnames = sorted(city_pnames)

        for bank_key, geom, centroid, label_prefix, base_aliases in (
            ("left", left_geom, left_centroid, "Лівий берег", LEFT_BANK_ALIASES),
            ("right", right_geom, right_centroid, "Правий берег", RIGHT_BANK_ALIASES),
        ):
            if (spec.city_norm, bank_key) in skip_keys:
                continue
            disp_name = f"{label_prefix} ({city_name})"
            alts = [*base_aliases, f"{label_prefix} {city_name}"]
            out.append(
                DerivedBankRow(
                    city_katottg_code=city_code,
                    city_name=city_name,
                    bank=bank_key,
                    name=disp_name,
                    alt_names=alts,
                    oblast_code=city["oblast_code"],
                    parent_names_norm=sorted_pnames,
                    centroid=centroid,
                    geometry=geom,
                )
            )
    return out


async def sync_river_banks(
    engine: AsyncEngine,
    osm_pbf_path: Path,
) -> list[DerivedBankRow]:
    """Wipe and regenerate all ``derived:river_bank`` rows in ``gazetteer``."""
    spec_norms = [s.city_norm for s in RIVER_BANK_SPECS]
    async with engine.connect() as conn:
        city_rows_raw = (
            (
                await conn.execute(
                    sql_text(
                        """
                    SELECT
                        id,
                        katottg_code,
                        name,
                        name_norm,
                        alt_names,
                        oblast_code,
                        parent_names_norm,
                        population,
                        ST_AsBinary(geometry) AS geom_wkb
                    FROM gazetteer
                    WHERE level = 'settlement'
                      AND katottg_category IN ('K', 'M')
                      AND name_norm = ANY(:norms)
                      AND GeometryType(geometry) IN ('POLYGON', 'MULTIPOLYGON')
                    """
                    ),
                    {"norms": spec_norms},
                )
            )
            .mappings()
            .all()
        )

        official_banks_raw = (
            (
                await conn.execute(
                    sql_text(
                        """
                    SELECT parent_names_norm, alt_names_norm
                    FROM gazetteer
                    WHERE level = 'city_district'
                      AND katottg_category = 'B'
                      AND GeometryType(geometry) IN ('POLYGON', 'MULTIPOLYGON')
                      AND (
                          'лівий берег' = ANY(alt_names_norm)
                          OR 'правий берег' = ANY(alt_names_norm)
                      )
                    """
                    )
                )
            )
            .mappings()
            .all()
        )

    existing_official: set[tuple[str, str]] = set()
    for row in official_banks_raw:
        pnames = set(row["parent_names_norm"] or ())
        alts = set(row["alt_names_norm"] or ())
        for norm in spec_norms:
            if norm in pnames:
                if "лівий берег" in alts:
                    existing_official.add((norm, "left"))
                if "правий берег" in alts:
                    existing_official.add((norm, "right"))

    cities = [
        RiverCity(
            id=int(r["id"]),
            katottg_code=str(r["katottg_code"]),
            name=str(r["name"]),
            name_norm=str(r["name_norm"]),
            alt_names=list(r["alt_names"] or ()),
            oblast_code=r["oblast_code"],
            parent_names_norm=list(r["parent_names_norm"] or ()),
            population=int(r["population"]) if r["population"] is not None else 0,
            geometry=wkb.loads(bytes(r["geom_wkb"])),
        )
        for r in city_rows_raw
    ]
    city_id_by_code = {c["katottg_code"]: c["id"] for c in cities}
    code_by_city_id = {c["id"]: c["katottg_code"] for c in cities}

    urban_points_by_code: dict[str, list[tuple[float, float]]] = {}
    if code_by_city_id:
        async with engine.connect() as conn:
            urban_rows = (
                await conn.execute(
                    sql_text(
                        """
                        SELECT parent_id, ST_X(centroid) AS lon, ST_Y(centroid) AS lat
                        FROM gazetteer
                        WHERE parent_id = ANY(:city_ids)
                          AND level IN ('street', 'landmark')
                        """
                    ),
                    {"city_ids": list(code_by_city_id)},
                )
            ).all()
        for pid, lon, lat in urban_rows:
            code = code_by_city_id.get(int(pid))
            if code is not None and lon is not None and lat is not None:
                urban_points_by_code.setdefault(code, []).append((float(lon), float(lat)))

    river_ways = load_river_ways_from_pbf(osm_pbf_path)
    derived = build_derived_bank_rows(
        cities,
        river_ways,
        existing_official_bank_keys=existing_official,
        urban_points_by_city_code=urban_points_by_code,
    )

    insert_sql = sql_text(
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
            parent_id,
            oblast_code,
            parent_names_norm,
            population,
            centroid,
            geometry,
            source
        ) VALUES (
            NULL,
            NULL,
            NULL,
            NULL,
            :level,
            :name,
            :name_norm,
            :alt_names,
            :alt_names_norm,
            :parent_id,
            :oblast_code,
            :parent_names_norm,
            NULL,
            ST_SetSRID(ST_GeomFromWKB(:centroid_wkb), 4326),
            ST_SetSRID(ST_GeomFromWKB(:geometry_wkb), 4326),
            :source
        )
        """
    )

    params = [
        {
            "level": GazetteerLevel.CITY_DISTRICT.value,
            "name": d.name,
            "name_norm": normalize_name(d.name),
            "alt_names": d.alt_names,
            "alt_names_norm": canonical_forms(
                d.name, GazetteerLevel.CITY_DISTRICT.value, d.alt_names
            ),
            "parent_id": city_id_by_code.get(d.city_katottg_code),
            "oblast_code": d.oblast_code,
            "parent_names_norm": d.parent_names_norm,
            "centroid_wkb": d.centroid.wkb,
            "geometry_wkb": d.geometry.wkb,
            "source": RIVER_BANK_SOURCE,
        }
        for d in derived
    ]

    async with engine.begin() as conn:
        await conn.execute(
            sql_text("DELETE FROM gazetteer WHERE source = :src"),
            {"src": RIVER_BANK_SOURCE},
        )
        if params:
            await conn.execute(insert_sql, params)
        await conn.execute(sql_text("ANALYZE gazetteer"))

    log.info("Synced %d derived river-bank zone(s) into gazetteer", len(derived))
    return derived
