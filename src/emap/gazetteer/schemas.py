"""Pydantic models for geo extraction inputs and gazetteer resolution outputs."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Compass = Literal["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
Part = Literal["N", "NE", "E", "SE", "S", "SW", "W", "NW", "center"]
PlaceKind = Literal[
    "settlement",
    "city_district",
    "street",
    "landmark",
    "road",
    "hromada",
    "raion",
    "oblast",
    "water",
    "foreign",
    "unknown",
]
Relation = Literal["at", "near", "past", "border", "sector"]
MatchMethod = Literal[
    "exact_name",
    "alt_name",
    "broad_level",
    "trigram",
    "landmark_token",
    "fallback_parent",
    "unresolved",
]
DisambiguationMethod = Literal[
    "unique",
    "parent_match",
    "post_parent",
    "post_oblast",
    "post_proximity",
    "reply_context",
    "recent_context",
    "source_default",
    "prominence_rank",
    "unresolved",
]


class PlaceInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    text: str = ""
    name: str
    kind: PlaceKind
    part: Part | None = None
    parent: str | None = None


class LocusInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    places: list[str]
    relation: Relation


class VectorInput(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    position: LocusInput | None = None
    from_: list[str] = Field(default_factory=list, alias="from")
    via: list[str] = Field(default_factory=list)
    to: list[str] = Field(default_factory=list)
    heading: Compass | None = None
    approach_from: Compass | None = None


class FeatureInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    threat: str
    impact: bool = False
    geometry: Literal["locus", "vector", "country"]
    locus: LocusInput | None = None
    vector: VectorInput | None = None


class GeoExtractionInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    places: list[PlaceInput] = Field(default_factory=list)
    features: list[FeatureInput] = Field(default_factory=list)


class ResolutionContext(BaseModel):
    """Extra location hints from the source channel, reply chain, and recent posts."""

    source_default_region_code: str | None = None
    reply_oblast_codes: list[str] = Field(default_factory=list)
    reply_points: list[tuple[float, float]] = Field(default_factory=list)  # (lon, lat)
    recent_oblast_codes: list[str] = Field(default_factory=list)
    recent_points: list[tuple[float, float]] = Field(default_factory=list)


class ResolvedPlace(BaseModel):
    place_id: str
    input_name: str
    input_kind: PlaceKind
    input_parent: str | None = None
    part: Part | None = None

    gazetteer_id: int | None = None
    katottg_code: str | None = None
    katottg_category: str | None = None
    level: str | None = None
    canonical_name: str | None = None
    oblast_code: str | None = None
    lat: float | None = None
    lon: float | None = None
    geometry_geojson: dict[str, Any] | None = None

    match_method: MatchMethod = "unresolved"
    disambiguation: DisambiguationMethod = "unresolved"
    confidence: float = 0.0
    candidates_count: int = 0

    @property
    def is_resolved(self) -> bool:
        return self.gazetteer_id is not None and self.lat is not None and self.lon is not None


class ResolvedFeature(BaseModel):
    threat: str
    impact: bool
    geometry_kind: Literal["locus", "vector", "country"]
    region_katottg_code: str | None = None
    oblast_code: str | None = None
    primary_lat: float | None = None
    primary_lon: float | None = None
    geometry_geojson: dict[str, Any] | None = None
    geometry_wkt: str | None = None  # SRID 4326
    vector_mode: str | None = None
    # Ray travel direction in degrees clockwise from North.
    bearing_deg: float | None = None
    unresolved_place_ids: list[str] = Field(default_factory=list)


class ResolvedPost(BaseModel):
    places: dict[str, ResolvedPlace] = Field(default_factory=dict)
    features: list[ResolvedFeature] = Field(default_factory=list)
    elapsed_ms: float = 0.0
