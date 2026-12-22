"""Turn resolved places into GeoJSON / WKT geometries for extracted features."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from shapely.geometry import (
    LineString,
    MultiLineString,
    MultiPoint,
    Point,
    box,
    mapping,
    shape,
)
from shapely.geometry.base import BaseGeometry
from shapely.ops import nearest_points

from emap.gazetteer.schemas import (
    Compass,
    FeatureInput,
    Part,
    ResolvedFeature,
    ResolvedPlace,
)

# Clockwise bearing in degrees from North.
COMPASS_BEARING_DEG: dict[Compass, float] = {
    "N": 0.0,
    "NE": 45.0,
    "E": 90.0,
    "SE": 135.0,
    "S": 180.0,
    "SW": 225.0,
    "W": 270.0,
    "NW": 315.0,
}

# Direction offsets (dx=east, dy=north) used to nudge points toward a `part` inside a polygon's
# bbox.
PART_OFFSET_VEC: dict[Part, tuple[float, float]] = {
    "center": (0.0, 0.0),
    "N": (0.0, 1.0),
    "NE": (0.75, 0.75),
    "E": (1.0, 0.0),
    "SE": (0.75, -0.75),
    "S": (0.0, -1.0),
    "SW": (-0.75, -0.75),
    "W": (-1.0, 0.0),
    "NW": (-0.75, 0.75),
}

_EARTH_RADIUS_KM = 6371.0088
_AREA_LEVELS = frozenset({"oblast", "raion", "hromada", "water", "city_district"})
# Only use border-inset anchors on large areas. City districts share long borders, so
# `nearest_points` tends to land on a random edge vertex instead of the district center.
_BORDER_ANCHOR_LEVELS = frozenset({"oblast", "raion", "hromada", "water"})


@dataclass(frozen=True, slots=True)
class ResolvedFeatureGeometry:
    geometry: BaseGeometry | None
    primary_point: Point | None
    vector_mode: str | None = None
    bearing_deg: float | None = None


def rounded_point(x: float, y: float) -> Point:
    return Point(round(x, 6), round(y, 6))


def is_polygonal(geom: BaseGeometry) -> bool:
    return geom.geom_type in ("Polygon", "MultiPolygon")


def polygon_centroid(geom: BaseGeometry) -> Point:
    """Return the polygon's centroid if it's inside the shape, otherwise fall back to a
    representative point.
    """
    c = geom.centroid
    if not geom.contains(c):
        c = geom.representative_point()
    return rounded_point(c.x, c.y)


def haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * _EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def destination_point(lon: float, lat: float, bearing_deg: float, distance_km: float) -> Point:
    ang = distance_km / _EARTH_RADIUS_KM
    brng = math.radians(bearing_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)

    lat2 = math.asin(
        math.sin(lat1) * math.cos(ang) + math.cos(lat1) * math.sin(ang) * math.cos(brng)
    )
    lon2 = lon1 + math.atan2(
        math.sin(brng) * math.sin(ang) * math.cos(lat1),
        math.cos(ang) - math.sin(lat1) * math.sin(lat2),
    )
    return rounded_point(math.degrees(lon2), math.degrees(lat2))


def _place_shape(place: ResolvedPlace) -> BaseGeometry | None:
    if place.geometry_geojson is not None:
        return shape(place.geometry_geojson)
    if place.lon is not None and place.lat is not None:
        return Point(place.lon, place.lat)
    return None


def _area_polygon(place: ResolvedPlace) -> BaseGeometry | None:
    """Return the polygon if this is an area-level place with polygonal geometry."""
    if place.level not in _AREA_LEVELS:
        return None
    geom = _place_shape(place)
    return geom if geom is not None and is_polygonal(geom) else None


def place_anchor_point(place: ResolvedPlace) -> Point | None:
    """Pick an anchor point for a resolved place, nudged toward `part` if one is specified."""
    if place.lon is None or place.lat is None:
        return None
    base_pt = Point(place.lon, place.lat)
    if not place.part or place.part == "center":
        return base_pt

    geom = _place_shape(place)
    if geom is None or not is_polygonal(geom):
        # No polygon, so just nudge the point ~5 km in the requested direction.
        if place.part in COMPASS_BEARING_DEG:
            return destination_point(place.lon, place.lat, COMPASS_BEARING_DEG[place.part], 5.0)
        return base_pt

    minx, miny, maxx, maxy = geom.bounds
    cx, cy = geom.centroid.x, geom.centroid.y
    dx, dy = PART_OFFSET_VEC[place.part]
    half_w = (maxx - minx) / 2.0
    half_h = (maxy - miny) / 2.0
    # Move 55% of the way from the centroid toward the bbox edge, then pull it back inside if
    # needed.
    target = Point(cx + dx * half_w * 0.55, cy + dy * half_h * 0.55)
    if geom.contains(target):
        return rounded_point(target.x, target.y)
    inside_pt, _ = nearest_points(geom, target)
    return rounded_point(inside_pt.x, inside_pt.y)


def clip_polygon_to_part(geom: BaseGeometry, part: Part | None) -> BaseGeometry:
    """Slice a polygon down to the half or quadrant matching `part`."""
    if not part or part == "center" or not is_polygonal(geom):
        return geom

    minx, miny, maxx, maxy = geom.bounds
    cx, cy = geom.centroid.x, geom.centroid.y
    pad_x = (maxx - minx) * 0.12
    pad_y = (maxy - miny) * 0.12

    clip_minx, clip_miny, clip_maxx, clip_maxy = minx, miny, maxx, maxy
    if "N" in part:
        clip_miny = cy - pad_y
    if "S" in part:
        clip_maxy = cy + pad_y
    if "E" in part:
        clip_minx = cx - pad_x
    if "W" in part:
        clip_maxx = cx + pad_x

    clipped = geom.intersection(box(clip_minx, clip_miny, clip_maxx, clip_maxy))
    if clipped.is_empty:
        return geom
    return clipped


def _dedupe_coords(points: list[Point], min_dist_deg: float = 1e-4) -> list[tuple[float, float]]:
    coords: list[tuple[float, float]] = []
    for pt in points:
        c = (round(pt.x, 6), round(pt.y, 6))
        if not coords:
            coords.append(c)
        else:
            prev = coords[-1]
            if math.hypot(c[0] - prev[0], c[1] - prev[1]) >= min_dist_deg:
                coords.append(c)
    return coords


def _build_locus(
    place_ids: list[str],
    relation: str,
    resolved: dict[str, ResolvedPlace],
) -> ResolvedFeatureGeometry:
    places = [resolved[pid] for pid in place_ids if pid in resolved and resolved[pid].is_resolved]
    if not places:
        return ResolvedFeatureGeometry(geometry=None, primary_point=None)

    if len(places) == 1:
        p = places[0]
        pt = place_anchor_point(p)
        area = _area_polygon(p)
        if area is not None:
            return ResolvedFeatureGeometry(
                geometry=clip_polygon_to_part(area, p.part), primary_point=pt
            )
        return ResolvedFeatureGeometry(geometry=pt, primary_point=pt)

    pts = [pt for p in places if (pt := place_anchor_point(p)) is not None]
    if not pts:
        return ResolvedFeatureGeometry(geometry=None, primary_point=None)

    if relation == "border":
        # Try the shared border of the first two polygons; otherwise just use the midpoint of all
        # anchors.
        shapes = [s for p in places if (s := _place_shape(p)) is not None]
        if len(shapes) >= 2 and all(is_polygonal(s) for s in shapes[:2]):
            border_geom = shapes[0].buffer(0.01).intersection(shapes[1].buffer(0.01))
            if not border_geom.is_empty:
                c = border_geom.representative_point()
                return ResolvedFeatureGeometry(
                    geometry=border_geom, primary_point=rounded_point(c.x, c.y)
                )
        mid = MultiPoint(pts).centroid
        return ResolvedFeatureGeometry(
            geometry=rounded_point(mid.x, mid.y),
            primary_point=rounded_point(mid.x, mid.y),
        )

    if relation == "sector":
        hull = MultiPoint(pts).convex_hull
        c = hull.centroid
        return ResolvedFeatureGeometry(geometry=hull, primary_point=rounded_point(c.x, c.y))

    # at / near / past
    return ResolvedFeatureGeometry(geometry=MultiPoint(pts), primary_point=pts[0])


def _bearing_deg(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Compute initial bearing in degrees clockwise from North."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _border_anchor_toward(
    place: ResolvedPlace,
    neighbor: ResolvedPlace,
    *,
    inset_fraction: float = 0.60,
) -> Point | None:
    """Place an anchor slightly inside ``place``'s border on the side facing ``neighbor``.

    Starting a trajectory at an oblast's dead center draws a misleading line across the whole
    oblast; insetting from the edge closest to the next point keeps it on the right side.
    An explicit ``part`` overrides this.
    """
    if place.level not in _BORDER_ANCHOR_LEVELS or (place.part and place.part != "center"):
        return place_anchor_point(place)

    poly = _place_shape(place)
    if poly is None or not is_polygonal(poly):
        return place_anchor_point(place)

    neighbor_geom = _place_shape(neighbor)
    if neighbor_geom is None:
        return place_anchor_point(place)

    if poly.contains(neighbor_geom):
        return place_anchor_point(place)

    border_pt, _ = nearest_points(poly, neighbor_geom)
    inward_ref = poly.centroid
    if not poly.contains(inward_ref):
        inward_ref = poly.representative_point()

    dist_inward = haversine_km(border_pt.x, border_pt.y, inward_ref.x, inward_ref.y)
    if dist_inward < 1.0:
        return rounded_point(border_pt.x, border_pt.y)

    step = dist_inward * inset_fraction
    brng = _bearing_deg(border_pt.x, border_pt.y, inward_ref.x, inward_ref.y)
    candidate = destination_point(border_pt.x, border_pt.y, brng, step)
    if poly.contains(candidate):
        return candidate
    snapped, _ = nearest_points(poly, candidate)
    return rounded_point(snapped.x, snapped.y)


def _sequence_points(seq: list[ResolvedPlace]) -> list[Point]:
    """
    Turn a place sequence into trajectory points, using border-aware anchors at area endpoints.
    """
    pts: list[Point] = []
    n = len(seq)
    for idx, place in enumerate(seq):
        pt: Point | None
        if idx == 0 and n >= 2:
            pt = _border_anchor_toward(place, seq[1], inset_fraction=0.60)
        elif idx == n - 1 and n >= 2:
            pt = _border_anchor_toward(place, seq[idx - 1], inset_fraction=0.60)
        else:
            pt = place_anchor_point(place)
        if pt is not None:
            pts.append(pt)
    return pts


def _build_vector(
    feature: FeatureInput,
    resolved: dict[str, ResolvedPlace],
) -> ResolvedFeatureGeometry:
    vec = feature.vector
    if vec is None:
        return ResolvedFeatureGeometry(geometry=None, primary_point=None)

    def get_places(ids: list[str]) -> list[ResolvedPlace]:
        return [resolved[pid] for pid in ids if pid in resolved and resolved[pid].is_resolved]

    from_places = get_places(vec.from_)
    pos_places = get_places(vec.position.places) if vec.position else []
    via_places = get_places(vec.via)
    to_places = get_places(vec.to)

    # Build one line branch per (origin, target) pair.
    origins: list[ResolvedPlace | None] = list(from_places) if from_places else [None]
    targets: list[ResolvedPlace | None] = list(to_places) if to_places else [None]
    middle: list[ResolvedPlace] = [*pos_places, *via_places]

    lines: list[LineString] = []
    for orig in origins:
        for tgt in targets:
            seq: list[ResolvedPlace] = []
            if orig is not None:
                seq.append(orig)
            seq.extend(middle)
            if tgt is not None:
                seq.append(tgt)
            pts = _sequence_points(seq)
            coords = _dedupe_coords(pts)
            if len(coords) >= 2:
                lines.append(LineString(coords))

    if lines:
        geom: BaseGeometry = lines[0] if len(lines) == 1 else MultiLineString(lines)
        # Prefer position, then last via, then target, then origin for the primary point.
        primary_place = (
            pos_places[0]
            if pos_places
            else (via_places[-1] if via_places else (to_places[0] if to_places else from_places[0]))
        )
        return ResolvedFeatureGeometry(
            geometry=geom,
            primary_point=place_anchor_point(primary_place),
            vector_mode="trajectory",
        )

    all_places = [*pos_places, *via_places, *to_places, *from_places]
    if not all_places:
        return ResolvedFeatureGeometry(geometry=None, primary_point=None)

    anchor = all_places[0]
    anchor_pt = place_anchor_point(anchor)
    if anchor_pt is None:
        return ResolvedFeatureGeometry(geometry=None, primary_point=None)

    # A ray only gives us a point and direction (no distance), so save the anchor and
    # pass the travel bearing along to the map.
    if vec.heading is not None:
        return ResolvedFeatureGeometry(
            geometry=anchor_pt,
            primary_point=anchor_pt,
            vector_mode="heading_ray",
            bearing_deg=COMPASS_BEARING_DEG[vec.heading],
        )

    if vec.approach_from is not None:
        # Coming from a direction means heading the opposite way.
        travel_bearing = (COMPASS_BEARING_DEG[vec.approach_from] + 180.0) % 360.0
        return ResolvedFeatureGeometry(
            geometry=anchor_pt,
            primary_point=anchor_pt,
            vector_mode="approach_ray",
            bearing_deg=travel_bearing,
        )

    # Only have a target or origin with no bearing.
    area = _area_polygon(anchor)
    if area is not None:
        return ResolvedFeatureGeometry(
            geometry=clip_polygon_to_part(area, anchor.part),
            primary_point=anchor_pt,
            vector_mode="target_area",
        )
    return ResolvedFeatureGeometry(
        geometry=anchor_pt,
        primary_point=anchor_pt,
        vector_mode="target_point",
    )


def _pick_primary_region(
    feature: FeatureInput,
    resolved: dict[str, ResolvedPlace],
) -> tuple[str | None, str | None]:
    """Choose the primary (katottg_code, oblast_code) for a feature.

    For vectors we check to -> position -> via (reversed) -> from. Places with a КАТОТТГ
    code take priority over ones without (like foreign launch sites).
    """
    ordered_ids: list[str] = []
    if feature.geometry == "locus" and feature.locus:
        ordered_ids.extend(feature.locus.places)
    elif feature.geometry == "vector" and feature.vector:
        ordered_ids.extend(feature.vector.to)
        if feature.vector.position:
            ordered_ids.extend(feature.vector.position.places)
        ordered_ids.extend(reversed(feature.vector.via))
        ordered_ids.extend(feature.vector.from_)

    for pid in ordered_ids:
        rp = resolved.get(pid)
        if rp and rp.is_resolved and rp.katottg_code:
            return rp.katottg_code, rp.oblast_code
    for pid in ordered_ids:
        rp = resolved.get(pid)
        if rp and rp.is_resolved and rp.oblast_code:
            return rp.katottg_code, rp.oblast_code
    return None, None


def _referenced_place_ids(feature: FeatureInput) -> list[str]:
    ids: list[str] = []
    if feature.locus:
        ids.extend(feature.locus.places)
    if feature.vector:
        if feature.vector.position:
            ids.extend(feature.vector.position.places)
        ids.extend(feature.vector.from_)
        ids.extend(feature.vector.via)
        ids.extend(feature.vector.to)
    return ids


def build_feature_geometry(
    feature: FeatureInput,
    resolved_places: dict[str, ResolvedPlace],
) -> ResolvedFeature:
    if feature.geometry == "country":
        return ResolvedFeature(
            threat=feature.threat,
            impact=feature.impact,
            geometry_kind="country",
        )

    unresolved = [
        pid
        for pid in _referenced_place_ids(feature)
        if pid not in resolved_places or not resolved_places[pid].is_resolved
    ]

    if feature.geometry == "locus" and feature.locus is not None:
        built = _build_locus(feature.locus.places, feature.locus.relation, resolved_places)
    elif feature.geometry == "vector" and feature.vector is not None:
        built = _build_vector(feature, resolved_places)
    else:
        built = ResolvedFeatureGeometry(geometry=None, primary_point=None)

    region_code, oblast_code = _pick_primary_region(feature, resolved_places)

    geom_geojson: dict[str, Any] | None = None
    geom_wkt: str | None = None
    if built.geometry is not None and not built.geometry.is_empty:
        geom_geojson = dict(mapping(built.geometry))
        geom_wkt = built.geometry.wkt

    return ResolvedFeature(
        threat=feature.threat,
        impact=feature.impact,
        geometry_kind=feature.geometry,
        region_katottg_code=region_code,
        oblast_code=oblast_code,
        primary_lat=built.primary_point.y if built.primary_point else None,
        primary_lon=built.primary_point.x if built.primary_point else None,
        geometry_geojson=geom_geojson,
        geometry_wkt=geom_wkt,
        vector_mode=built.vector_mode,
        bearing_deg=built.bearing_deg,
        unresolved_place_ids=unresolved,
    )
