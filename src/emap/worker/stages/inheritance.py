"""Converts resolved gazetteer features into ``PreparedFeature`` objects.

Reply context is already handled upstream by the extraction model (``geo_extract.md``), not here.
Any non-country-wide feature without a resolved location gets dropped instead of guessing from
neighboring posts.
"""

from __future__ import annotations

from emap.gazetteer.schemas import ResolvedFeature, ResolvedPost
from emap.worker.protocols import MessageContext, PreparedFeature
from emap.worker.stages.extraction import map_threat_to_category


def _point_wkt(lon: float | None, lat: float | None) -> str | None:
    if lon is None or lat is None:
        return None
    return f"POINT({lon:.6f} {lat:.6f})"


def _collect_place_names(resolved: ResolvedPost) -> tuple[str, ...]:
    names: list[str] = []
    for place in resolved.places.values():
        label = place.canonical_name or place.input_name
        if label and label not in names:
            names.append(label)
    return tuple(names)


def prepare_features(resolved: ResolvedPost, ctx: MessageContext) -> list[PreparedFeature]:
    del ctx  # extraction model already incorporates reply context
    prepared: list[PreparedFeature] = []
    place_names = _collect_place_names(resolved)

    for idx, feat in enumerate(resolved.features):
        item = _prepare_one(idx, feat, place_names)
        if item is not None:
            prepared.append(item)
    return prepared


def _prepare_one(
    idx: int,
    feat: ResolvedFeature,
    place_names: tuple[str, ...],
) -> PreparedFeature | None:
    category = map_threat_to_category(feat.threat)
    threat_subtype = feat.threat

    region_code = feat.region_katottg_code
    oblast_code = feat.oblast_code
    lat = feat.primary_lat
    lon = feat.primary_lon
    geom_wkt = feat.geometry_wkt

    if feat.geometry_kind != "country":
        has_location = any(v is not None for v in (region_code, oblast_code, geom_wkt))
        if not has_location:
            return None

    centroid_wkt = _point_wkt(lon, lat)
    return PreparedFeature(
        feature_index=idx,
        category=category,
        threat_subtype=threat_subtype,
        impact=feat.impact,
        geometry_kind=feat.geometry_kind,
        region_katottg_code=region_code,
        oblast_code=oblast_code,
        primary_lat=lat,
        primary_lon=lon,
        geometry_wkt=geom_wkt,
        centroid_wkt=centroid_wkt,
        vector_mode=feat.vector_mode,
        bearing_deg=feat.bearing_deg,
        place_names=place_names,
        inherited_category=False,
        inherited_region=False,
    )
