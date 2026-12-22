"""Gazetteer helpers for loading КАТОТТГ + OSM data, resolving places, and building geometries."""

from emap.gazetteer.geometry import ResolvedFeatureGeometry, build_feature_geometry
from emap.gazetteer.loader import LoadStats, load_gazetteer
from emap.gazetteer.normalize import canonical_forms, normalize_name
from emap.gazetteer.resolver import GazetteerResolver
from emap.gazetteer.river_banks import DerivedBankRow, sync_river_banks
from emap.gazetteer.schemas import (
    FeatureInput,
    GeoExtractionInput,
    LocusInput,
    PlaceInput,
    ResolutionContext,
    ResolvedFeature,
    ResolvedPlace,
    ResolvedPost,
    VectorInput,
)

__all__ = [
    "DerivedBankRow",
    "FeatureInput",
    "GazetteerResolver",
    "GeoExtractionInput",
    "LoadStats",
    "LocusInput",
    "PlaceInput",
    "ResolutionContext",
    "ResolvedFeature",
    "ResolvedFeatureGeometry",
    "ResolvedPlace",
    "ResolvedPost",
    "VectorInput",
    "build_feature_geometry",
    "canonical_forms",
    "load_gazetteer",
    "normalize_name",
    "sync_river_banks",
]
