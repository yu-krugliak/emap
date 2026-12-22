"""Match extracted place mentions against the PostGIS gazetteer.

We gather candidates by progressively loosening the query: exact name, broader level,
trigram similarity, token matching inside the parent city, and finally falling back to the
parent itself. Pass 1 locks in unambiguous places as anchors, and pass 2 disambiguates the
rest against them (`_disambiguate`).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from shapely.geometry import Point, shape
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from emap.gazetteer.geometry import build_feature_geometry, haversine_km
from emap.gazetteer.normalize import normalize_name, query_forms
from emap.gazetteer.schemas import (
    DisambiguationMethod,
    GeoExtractionInput,
    MatchMethod,
    PlaceInput,
    PlaceKind,
    ResolutionContext,
    ResolvedPlace,
    ResolvedPost,
)

KIND_TO_LEVELS: dict[PlaceKind, tuple[str, ...]] = {
    "oblast": ("oblast",),
    "raion": ("raion",),
    "hromada": ("hromada",),
    "settlement": ("settlement",),
    "city_district": ("city_district",),
    "water": ("water",),
    "foreign": ("foreign",),
    "landmark": ("landmark",),
    "street": ("street",),
    "road": ("road",),
    "unknown": ("settlement", "oblast", "raion", "hromada", "city_district", "water", "foreign"),
}

# Fallback levels when the primary level returns no matches.
BROAD_LEVELS: dict[PlaceKind, tuple[str, ...]] = {
    "oblast": ("oblast", "settlement", "foreign"),
    "raion": ("raion", "city_district", "hromada"),
    "hromada": ("hromada", "settlement", "raion"),
    "settlement": ("settlement", "city_district", "hromada", "foreign"),
    "city_district": ("city_district", "settlement", "raion", "landmark"),
    "water": ("water", "settlement"),
    "foreign": ("foreign", "settlement", "oblast"),
    "landmark": ("landmark", "city_district", "settlement"),
    "street": ("street", "landmark"),
    "road": ("road", "landmark"),
    "unknown": ("settlement", "oblast", "raion", "hromada", "city_district", "water", "foreign"),
}

# Rough prominence score by КАТОТТГ category, used as a last-resort tie-breaker for homonyms.
_CATEGORY_PRIORITY: dict[str | None, int] = {
    "O": 100,  # oblast
    "K": 95,  # special-status city (Kyiv, Sevastopol)
    "M": 80,  # city (місто)
    "P": 70,  # raion
    "H": 60,  # hromada
    "B": 55,  # official city district
    "T": 50,  # former urban-type settlement
    "X": 45,  # settlement (селище)
    "C": 20,  # village (село)
    None: 30,  # OSM-only / seed
}

_LEVEL_PRIORITY: dict[str, int] = {
    "oblast": 100,
    "settlement": 80,
    "raion": 70,
    "hromada": 60,
    "city_district": 55,
    "water": 50,
    "foreign": 50,
    "landmark": 40,
    "road": 30,
    "street": 25,
}

_MAJOR_CATEGORIES = frozenset({"O", "K", "M"})
_CITY_CATEGORIES = frozenset({"K", "M"})
_PARENT_HINT_CATEGORIES = frozenset({"O", "K", "M", "P", "H"})
_ANCHOR_LEVELS = frozenset({"settlement", "raion", "hromada", "city_district"})
_STREET_KINDS = frozenset({"landmark", "street", "road"})
_PARENT_NAMED_KINDS = frozenset({"city_district", "landmark", "street", "road"})
_POINT_ANCHORED_KINDS = frozenset({"settlement", "hromada", "raion", "city_district", "landmark"})

_STOP_TOKENS = frozenset(
    {
        "в",
        "у",
        "на",
        "та",
        "і",
        "й",
        "район",
        "область",
        "громада",
        "місто",
        "село",
        "станція",
        "метро",
        "вулиця",
        "вул",
        "улица",
        "ул",
        "проспект",
        "просп",
        "бульвар",
        "бул",
        "провулок",
        "пров",
        "переулок",
        "пер",
        "площа",
        "набережна",
        "шосе",
        "узвіз",
        "алея",
        "термінал",
        "парк",
        "фабрика",
        "завод",
        "об'єкт",
        "будівля",
    }
)
_GENERIC_LANDMARK_TOKENS = frozenset(
    {"тютюнова", "технологічний", "промисловий", "житловий", "торговий", "центральний"}
)
_TOKEN_RE = re.compile(r"[0-9a-zа-яіїєґ'-]{3,}", re.IGNORECASE)
# Leading modifiers people routinely drop from compound village names (e.g., "Петрівці" -> "Нові
# Петрівці").
_COMPOUND_SETTLEMENT_PREFIX_RE = (
    r"^(?:"
    r"нов[іаеий]+|стар[іаеий]+|велик[іаеий]+|мал[іаеий]+|"
    r"верхн[іаєій]+|нижн[іаєій]+|середн[іаєій]+|"
    r"північн[іаеий]+|південн[іаеий]+|східн[іаеий]+|західн[іаеий]+|"
    r"перш[іаеий]+|друг[іаеий]+|"
    r"софіївськ[аийі]+|петропавлівськ[аийі]+|микільськ[аийі]+|михайлівськ[аийі]+"
    r") "
)

_BASE_CONFIDENCE: dict[MatchMethod, float] = {
    "exact_name": 1.0,
    "alt_name": 0.95,
    "broad_level": 0.85,
    "landmark_token": 0.80,
    "fallback_parent": 0.60,
    "unresolved": 0.0,
}

_Anchors = list[tuple[float, float]]


@dataclass(frozen=True, slots=True)
class Candidate:
    id: int
    katottg_code: str | None
    katottg_category: str | None
    level: str
    name: str
    name_norm: str
    oblast_code: str | None
    parent_names_norm: tuple[str, ...]
    population: int | None
    lon: float
    lat: float
    geometry_geojson: dict[str, Any] | None
    match_method: MatchMethod
    similarity: float = 1.0


_Pick = tuple[Candidate, DisambiguationMethod]


@dataclass(frozen=True, slots=True)
class _PlaceHints:
    """Resolved info from a place's extracted `parent` field."""

    parent_forms: list[str]
    parent_oblast_codes: set[str]
    parent_cands: list[Candidate]

    @property
    def has_parent(self) -> bool:
        return bool(self.parent_forms or self.parent_oblast_codes)


@dataclass(slots=True)
class _PostAnchors:
    """Already-resolved places from the same post, used to anchor ambiguous ones."""

    oblast_codes: set[str] = field(default_factory=set)
    parent_names: set[str] = field(default_factory=set)
    points: _Anchors = field(default_factory=list)

    def record(self, cand: Candidate) -> None:
        if cand.oblast_code:
            self.oblast_codes.add(cand.oblast_code)
        self.parent_names.add(cand.name_norm)
        if cand.level in _ANCHOR_LEVELS:
            self.points.append((cand.lon, cand.lat))


@dataclass(frozen=True, slots=True)
class _SourceDefault:
    """Default region configured on the source channel, if any."""

    region: Candidate | None = None
    oblast_code: str | None = None

    @property
    def city(self) -> Candidate | None:
        """Return the default region if it's a settlement."""
        r = self.region
        return r if r is not None and r.level == "settlement" else None


_CANDIDATE_COLUMNS = """
    g.id,
    g.katottg_code,
    g.katottg_category,
    g.level,
    g.name,
    g.name_norm,
    g.oblast_code,
    g.parent_names_norm,
    g.population,
    ST_X(g.centroid) AS lon,
    ST_Y(g.centroid) AS lat,
    CASE
        WHEN g.level IN ('oblast', 'raion', 'hromada', 'water', 'city_district')
             AND GeometryType(g.geometry) IN ('POLYGON', 'MULTIPOLYGON')
        THEN ST_AsGeoJSON(g.geometry, 5)
        ELSE NULL
    END AS geom_json"""

_CANDIDATE_SELECT = "SELECT" + _CANDIDATE_COLUMNS + "\nFROM gazetteer g\n"
_TRIGRAM_SELECT = (
    "SELECT" + _CANDIDATE_COLUMNS + ",\n    similarity(g.name_norm, :q) AS sim\nFROM gazetteer g\n"
)


def _scope_clause(
    params: dict[str, Any], parent_norms: list[str] | None, oblast_code: str | None
) -> str:
    """Build an optional SQL filter scoped to parent names or an oblast code."""
    if parent_norms:
        params["parents"] = parent_norms
        return "\n  AND g.parent_names_norm && :parents"
    if oblast_code:
        params["oblast_code"] = oblast_code
        return "\n  AND g.oblast_code = :oblast_code"
    return ""


def _row_to_candidate(row: Any, match_method: MatchMethod, similarity: float = 1.0) -> Candidate:
    geom_json = row.geom_json
    geom_dict = json.loads(geom_json) if geom_json else None
    return Candidate(
        id=int(row.id),
        katottg_code=row.katottg_code,
        katottg_category=row.katottg_category,
        level=str(row.level),
        name=str(row.name),
        name_norm=str(row.name_norm),
        oblast_code=row.oblast_code,
        parent_names_norm=tuple(row.parent_names_norm or ()),
        population=int(row.population) if row.population is not None else None,
        lon=float(row.lon),
        lat=float(row.lat),
        geometry_geojson=geom_dict,
        match_method=match_method,
        similarity=similarity,
    )


def _prominence_key(c: Candidate) -> tuple[float, int, int, int]:
    return (
        round(c.similarity, 3),
        _CATEGORY_PRIORITY.get(c.katottg_category, 30),
        c.population or 0,
        _LEVEL_PRIORITY.get(c.level, 0),
    )


def _min_dist_km(lon: float, lat: float, anchors: _Anchors) -> float:
    return min(haversine_km(lon, lat, ax, ay) for ax, ay in anchors)


def _points(cands: Iterable[Candidate]) -> _Anchors:
    return [(c.lon, c.lat) for c in cands]


def _filter_by_parent(
    candidates: list[Candidate],
    parent_forms: list[str],
    parent_oblast_codes: set[str],
) -> list[Candidate]:
    if not parent_forms and not parent_oblast_codes:
        return []
    parent_set = set(parent_forms)
    matched = [
        c
        for c in candidates
        if (parent_set and bool(parent_set.intersection(c.parent_names_norm)))
        or (parent_oblast_codes and c.oblast_code in parent_oblast_codes)
    ]
    # Prefer direct parent-name hits over broader oblast-only matches.
    direct = [
        c for c in matched if parent_set and bool(parent_set.intersection(c.parent_names_norm))
    ]
    return direct if direct else matched


def _pick_by_proximity(
    candidates: list[Candidate],
    anchor_points: _Anchors,
    max_dist_km: float = 130.0,
) -> tuple[Candidate | None, float]:
    """Return the closest candidate within ``max_dist_km`` of the anchors, plus its distance."""
    if not anchor_points or not candidates:
        return None, float("inf")
    scored = [(_min_dist_km(c.lon, c.lat, anchor_points), c) for c in candidates]
    scored.sort(
        key=lambda pair: (pair[0], -_prominence_key(pair[1])[1], -(pair[1].population or 0))
    )
    best_dist, best_cand = scored[0]
    if best_dist <= max_dist_km:
        return best_cand, best_dist
    return None, best_dist


def _prefer_exact_and_major(pool: list[Candidate]) -> list[Candidate]:
    """Keep only exact-name matches if there are any; otherwise return the whole pool."""
    exact = [c for c in pool if c.match_method == "exact_name"]
    return exact if exact else pool


def _unique_major_city(pool: list[Candidate]) -> Candidate | None:
    cities = [c for c in pool if c.katottg_category in _CITY_CATEGORIES]
    if len(cities) == 1:
        return cities[0]
    return None


def _pick_closest_to_parents(
    candidates: list[Candidate],
    parent_cands: list[Candidate],
    max_dist_deg: float = 0.45,
) -> Candidate | None:
    """Pick the candidate closest to a parent's polygon, which catches places sitting just over the
    border.
    """
    if not parent_cands or not candidates:
        return None
    parent_shapes = [
        shape(pc.geometry_geojson) if pc.geometry_geojson is not None else Point(pc.lon, pc.lat)
        for pc in parent_cands
    ]
    scored: list[tuple[float, Candidate]] = []
    for c in candidates:
        pt = Point(c.lon, c.lat)
        min_d = min(ps.distance(pt) for ps in parent_shapes)
        scored.append((min_d, c))
    scored.sort(
        key=lambda pair: (pair[0], -_prominence_key(pair[1])[1], -(pair[1].population or 0))
    )
    best_d, best_c = scored[0]
    return best_c if best_d <= max_dist_deg else None


def _pick_local_fallback(candidates: list[Candidate], anchor_points: _Anchors) -> Candidate:
    scored = [(_min_dist_km(c.lon, c.lat, anchor_points), c) for c in candidates]
    best_dist = min(d for d, _ in scored)
    # Paired villages (like Нові/Старі Петрівці) are only a few km apart, so let prominence break
    # ties.
    near_band = [(d, c) for d, c in scored if d <= best_dist + 8.0]
    near_band.sort(key=lambda pair: (_prominence_key(pair[1]), -pair[0]), reverse=True)
    return near_band[0][1]


def _to_resolved_place(
    place: PlaceInput,
    cand: Candidate,
    disambig: DisambiguationMethod,
    candidates_count: int,
    *,
    override_method: MatchMethod | None = None,
) -> ResolvedPlace:
    method = override_method or cand.match_method
    base_conf = min(0.85, cand.similarity) if method == "trigram" else _BASE_CONFIDENCE[method]
    if (
        disambig == "prominence_rank"
        and candidates_count > 1
        and cand.katottg_category not in _MAJOR_CATEGORIES
    ):
        # Penalize confidence a bit since we only fell back to prominence to break a tie.
        base_conf *= 0.80
    return ResolvedPlace(
        place_id=place.id,
        input_name=place.name,
        input_kind=place.kind,
        input_parent=place.parent,
        part=place.part,
        gazetteer_id=cand.id,
        katottg_code=cand.katottg_code,
        katottg_category=cand.katottg_category,
        level=cand.level,
        canonical_name=cand.name,
        oblast_code=cand.oblast_code,
        lat=cand.lat,
        lon=cand.lon,
        geometry_geojson=cand.geometry_geojson,
        match_method=method,
        disambiguation=disambig,
        confidence=round(base_conf, 3),
        candidates_count=candidates_count,
    )


def _unresolved_place(place: PlaceInput) -> ResolvedPlace:
    return ResolvedPlace(
        place_id=place.id,
        input_name=place.name,
        input_kind=place.kind,
        input_parent=place.parent,
        part=place.part,
    )


# Disambiguation chain: each helper either returns a pick or None to fall through.


def _by_parent(
    candidates: list[Candidate], hints: _PlaceHints, anchors: _PostAnchors
) -> _Pick | None:
    if not hints.has_parent:
        return None
    narrowed = _filter_by_parent(candidates, hints.parent_forms, hints.parent_oblast_codes)
    if narrowed:
        narrowed = _prefer_exact_and_major(narrowed)
    if len(narrowed) == 1:
        return narrowed[0], "parent_match"
    if narrowed:
        # Within a given oblast or raion, a single city beats same-named villages.
        unique_city = _unique_major_city(narrowed)
        if unique_city is not None:
            return unique_city, "parent_match"
        if anchors.points:
            prox, _ = _pick_by_proximity(narrowed, anchors.points, max_dist_km=100.0)
            if prox is not None:
                return prox, "parent_match"
        return max(narrowed, key=_prominence_key), "parent_match"
    # Sometimes a border village gets tagged with the neighboring oblast as its parent.
    if hints.parent_cands:
        border_match = _pick_closest_to_parents(
            _prefer_exact_and_major(candidates), hints.parent_cands
        )
        if border_match is not None:
            return border_match, "parent_match"
    return None


def _by_post_parent(
    place: PlaceInput, candidates: list[Candidate], anchors: _PostAnchors
) -> _Pick | None:
    if not anchors.parent_names or place.kind not in _PARENT_NAMED_KINDS:
        return None
    by_post_parent = [
        c for c in candidates if anchors.parent_names.intersection(c.parent_names_norm)
    ]
    if len(by_post_parent) == 1:
        return by_post_parent[0], "post_parent"
    if by_post_parent:
        return max(by_post_parent, key=_prominence_key), "post_parent"
    return None


def _oblast_pick(oblast_pool: list[Candidate]) -> _Pick | None:
    """Return the sole candidate in the post's oblasts, or the sole major city among them."""
    if len(oblast_pool) == 1:
        return oblast_pool[0], "post_oblast"
    unique_city = _unique_major_city(oblast_pool)
    return (unique_city, "post_oblast") if unique_city is not None else None


def _by_post_location(
    place: PlaceInput, pool: list[Candidate], anchors: _PostAnchors
) -> _Pick | None:
    if not anchors.points or place.kind not in _POINT_ANCHORED_KINDS:
        return None
    oblast_pool = (
        [c for c in pool if c.oblast_code in anchors.oblast_codes] if anchors.oblast_codes else []
    )
    if oblast_pool:
        hit = _oblast_pick(oblast_pool)
        if hit is not None:
            return hit
        prox, _ = _pick_by_proximity(oblast_pool, anchors.points, max_dist_km=150.0)
        if prox is not None:
            return prox, "post_oblast"
        return max(oblast_pool, key=_prominence_key), "post_oblast"

    prox, _ = _pick_by_proximity(pool, anchors.points, max_dist_km=100.0)
    if prox is not None:
        return prox, "post_proximity"
    return None


def _by_post_oblast(pool: list[Candidate], anchors: _PostAnchors) -> _Pick | None:
    if not anchors.oblast_codes:
        return None
    oblast_pool = [c for c in pool if c.oblast_code in anchors.oblast_codes]
    if not oblast_pool:
        return None
    return _oblast_pick(oblast_pool) or (max(oblast_pool, key=_prominence_key), "post_oblast")


def _by_context(
    pool: list[Candidate],
    oblast_codes: list[str],
    points: _Anchors,
    method: DisambiguationMethod,
) -> _Pick | None:
    """Try matching against oblasts/points from related messages (reply chain or recent window)."""
    if not (oblast_codes or points):
        return None
    ctx_pool = [c for c in pool if c.oblast_code in set(oblast_codes)]
    if len(ctx_pool) == 1:
        return ctx_pool[0], method
    if ctx_pool:
        prox, _ = _pick_by_proximity(ctx_pool, points, max_dist_km=150.0)
        return (prox or max(ctx_pool, key=_prominence_key)), method
    if points:
        prox, _ = _pick_by_proximity(pool, points, max_dist_km=100.0)
        if prox is not None:
            return prox, method
    return None


def _by_source_default(pool: list[Candidate], default: _SourceDefault) -> _Pick | None:
    if not default.oblast_code:
        return None
    def_pool = [
        c
        for c in pool
        if c.oblast_code == default.oblast_code or c.katottg_code == default.oblast_code
    ]
    if len(def_pool) == 1:
        return def_pool[0], "source_default"
    city = default.city
    if def_pool:
        if city is not None:
            prox, _ = _pick_by_proximity(def_pool, _points([city]), max_dist_km=60.0)
            if prox is not None:
                return prox, "source_default"
        return max(def_pool, key=_prominence_key), "source_default"
    # A default city can have a different oblast_code than its suburbs (like Kyiv UA80 vs
    # Kyiv Oblast UA32), so accept a nearby homonym unless there's a unique major city elsewhere.
    if city is not None and _unique_major_city(pool) is None:
        prox, _ = _pick_by_proximity(pool, _points([city]), max_dist_km=60.0)
        if prox is not None:
            return prox, "source_default"
    return None


def _by_unique_city(pool: list[Candidate]) -> _Pick | None:
    unique_city = _unique_major_city(pool)
    return (unique_city, "prominence_rank") if unique_city is not None else None


def _disambiguate(
    place: PlaceInput,
    candidates: list[Candidate],
    hints: _PlaceHints,
    anchors: _PostAnchors,
    ctx: ResolutionContext,
    default: _SourceDefault,
) -> _Pick:
    if len(candidates) == 1:
        return candidates[0], "unique"
    pool = _prefer_exact_and_major(candidates)
    # Priority order: a unique major city beats the recent-messages window, since an unqualified
    # city name almost always means the city itself rather than a village from an earlier post.
    return (
        _by_parent(candidates, hints, anchors)
        or _by_post_parent(place, candidates, anchors)
        or _by_post_location(place, pool, anchors)
        or _by_post_oblast(pool, anchors)
        or _by_context(pool, ctx.reply_oblast_codes, ctx.reply_points, "reply_context")
        or _by_source_default(pool, default)
        or _by_unique_city(pool)
        or _by_context(pool, ctx.recent_oblast_codes, ctx.recent_points, "recent_context")
        or (max(pool, key=_prominence_key), "prominence_rank")
    )


def _defer_single_match(
    place: PlaceInput,
    only: Candidate,
    hints: _PlaceHints,
    default: _SourceDefault,
    n_places: int,
) -> bool:
    """Decide if a single candidate should wait for pass 2 instead of locking in immediately.

    A lone non-city match can be a false positive when we have local context (for example,
    a shortened suburb name matching a tiny village across the country).
    """
    if place.kind != "settlement" or only.katottg_category in _MAJOR_CATEGORIES:
        return False
    if hints.parent_cands:
        return not _filter_by_parent([only], hints.parent_forms, hints.parent_oblast_codes)
    return n_places > 1 or (
        default.region is not None
        and haversine_km(only.lon, only.lat, default.region.lon, default.region.lat) > 80.0
    )


def _parent_or_default_fallback(
    place: PlaceInput, hints: _PlaceHints, default: _SourceDefault
) -> ResolvedPlace:
    """Fall back to the parent or channel default region for an unindexed landmark, street, road, or
    district.
    """
    if place.kind in _PARENT_NAMED_KINDS:
        if hints.parent_cands:
            return _to_resolved_place(
                place,
                max(hints.parent_cands, key=_prominence_key),
                "parent_match",
                0,
                override_method="fallback_parent",
            )
        if default.region is not None:
            return _to_resolved_place(
                place, default.region, "source_default", 0, override_method="fallback_parent"
            )
    return _unresolved_place(place)


class GazetteerResolver:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def resolve_post(
        self,
        extraction: GeoExtractionInput,
        context: ResolutionContext | None = None,
    ) -> ResolvedPost:
        """Resolve every place in a post and build geometries for its features."""
        t0 = time.perf_counter()
        ctx = context or ResolutionContext()

        async with AsyncSession(self._engine) as session:
            resolved_places = await self._resolve_places(session, extraction.places, ctx)

        resolved_features = [
            build_feature_geometry(feat, resolved_places) for feat in extraction.features
        ]
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ResolvedPost(
            places=resolved_places,
            features=resolved_features,
            elapsed_ms=elapsed_ms,
        )

    async def lookup_region_by_code(
        self, session: AsyncSession, katottg_code: str
    ) -> Candidate | None:
        stmt = sql_text(_CANDIDATE_SELECT + " WHERE g.katottg_code = :code LIMIT 1")
        row = (await session.execute(stmt, {"code": katottg_code})).first()
        return _row_to_candidate(row, "exact_name") if row is not None else None

    async def _fetch_exact_candidates(
        self,
        session: AsyncSession,
        forms: list[str],
        levels: tuple[str, ...],
        *,
        broad: bool = False,
        parent_norms: list[str] | None = None,
        oblast_code: str | None = None,
    ) -> list[Candidate]:
        if not forms:
            return []
        params: dict[str, Any] = {
            "levels": list(levels),
            "forms": forms,
            "primary_form": forms[0],
        }
        stmt = sql_text(
            _CANDIDATE_SELECT
            + """
            WHERE g.level = ANY(:levels)
              AND (g.name_norm = ANY(:forms) OR g.alt_names_norm && :forms)"""
            + _scope_clause(params, parent_norms, oblast_code)
            + """
            ORDER BY
                (g.name_norm = :primary_form) DESC,
                (g.katottg_category IN ('O', 'K', 'M')) DESC,
                g.population DESC NULLS LAST
            LIMIT 250
            """
        )
        rows = (await session.execute(stmt, params)).fetchall()
        primary = forms[0]
        candidates: list[Candidate] = []
        for row in rows:
            if broad:
                method: MatchMethod = "broad_level"
            elif row.name_norm == primary:
                method = "exact_name"
            else:
                method = "alt_name"
            candidates.append(_row_to_candidate(row, method, similarity=1.0))
        return candidates

    async def _fetch_trigram_candidates(
        self,
        session: AsyncSession,
        q: str,
        levels: tuple[str, ...],
        threshold: float = 0.50,
        *,
        parent_norms: list[str] | None = None,
        oblast_code: str | None = None,
    ) -> list[Candidate]:
        if len(q) < 4:
            return []
        params: dict[str, Any] = {"q": q, "levels": list(levels), "thr": threshold}
        stmt = sql_text(
            _TRIGRAM_SELECT
            + """
            WHERE g.level = ANY(:levels)
              AND g.name_norm % :q
              AND similarity(g.name_norm, :q) >= :thr"""
            + _scope_clause(params, parent_norms, oblast_code)
            + """
            ORDER BY sim DESC
            LIMIT 15
            """
        )
        rows = (await session.execute(stmt, params)).fetchall()
        return [_row_to_candidate(row, "trigram", similarity=float(row.sim)) for row in rows]

    async def _fetch_landmark_token_candidates(
        self,
        session: AsyncSession,
        place_name: str,
        parent_norms: list[str],
        *,
        levels: tuple[str, ...] = ("landmark", "city_district"),
    ) -> list[Candidate]:
        """
        Find multi-word landmarks or streets inside the parent city that match every specific token.
        """
        tokens = [
            t.lower()
            for t in _TOKEN_RE.findall(normalize_name(place_name, strip_prefix=False))
            if t.lower() not in _STOP_TOKENS
        ]
        specific_tokens = [t for t in tokens if t not in _GENERIC_LANDMARK_TOKENS]
        if not specific_tokens or not parent_norms:
            return []
        query_tokens = sorted(set(specific_tokens), key=len, reverse=True)[:3]
        patterns = [f"%{t[:6]}%" if len(t) > 6 else f"%{t}%" for t in query_tokens]

        stmt = sql_text(
            _CANDIDATE_SELECT
            + """
            WHERE g.level = ANY(:levels)
              AND g.parent_names_norm && :parents
              AND g.name_norm ILIKE ALL(:patterns)
            LIMIT 15
            """
        )
        rows = (
            await session.execute(
                stmt, {"levels": list(levels), "parents": parent_norms, "patterns": patterns}
            )
        ).fetchall()
        if not rows:
            return []

        scored: list[Candidate] = []
        for row in rows:
            cname = str(row.name_norm)
            hits = sum(1 for t in query_tokens if (t[:5] in cname))
            if hits == len(query_tokens):
                sim = min(0.95, 0.65 + 0.10 * hits)
                scored.append(_row_to_candidate(row, "landmark_token", similarity=sim))
        scored.sort(key=lambda c: c.similarity, reverse=True)
        return scored

    async def _fetch_compound_settlement_candidates(
        self,
        session: AsyncSession,
        forms: list[str],
        anchor_points: _Anchors,
        *,
        radius_km: float = 45.0,
    ) -> list[Candidate]:
        """Look for settlements named "<modifier> <form>" within ``radius_km`` of the anchors."""
        single_words = [f for f in forms if " " not in f and len(f) >= 4]
        if not single_words or not anchor_points:
            return []
        min_lon = min(ax for ax, _ in anchor_points) - (radius_km / 65.0 + 0.05)
        max_lon = max(ax for ax, _ in anchor_points) + (radius_km / 65.0 + 0.05)
        min_lat = min(ay for _, ay in anchor_points) - (radius_km / 111.0 + 0.05)
        max_lat = max(ay for _, ay in anchor_points) + (radius_km / 111.0 + 0.05)
        suffix_patterns = [f"% {w}" for w in single_words]

        stmt = sql_text(
            _CANDIDATE_SELECT
            + """
            WHERE g.level = 'settlement'
              AND g.name_norm LIKE ANY(:suffix_patterns)
              AND g.name_norm ~ :prefix_re
              AND g.centroid && ST_MakeEnvelope(:min_lon, :min_lat, :max_lon, :max_lat, 4326)
            ORDER BY g.population DESC NULLS LAST
            LIMIT 30
            """
        )
        rows = (
            await session.execute(
                stmt,
                {
                    "suffix_patterns": suffix_patterns,
                    "prefix_re": _COMPOUND_SETTLEMENT_PREFIX_RE,
                    "min_lon": min_lon,
                    "min_lat": min_lat,
                    "max_lon": max_lon,
                    "max_lat": max_lat,
                },
            )
        ).fetchall()
        out: list[Candidate] = []
        for row in rows:
            cand = _row_to_candidate(row, "broad_level", similarity=0.90)
            if _min_dist_km(cand.lon, cand.lat, anchor_points) <= radius_km:
                out.append(cand)
        return out

    async def _fetch_local_settlement_fallbacks(
        self,
        session: AsyncSession,
        forms: list[str],
        anchor_points: _Anchors,
        *,
        radius_km: float = 45.0,
    ) -> list[Candidate]:
        """
        Try matching a nearby city district first, then compound-name settlements near the anchors.
        """
        if not forms or not anchor_points:
            return []
        district_radius_km = min(radius_km, 30.0)
        districts = await self._fetch_exact_candidates(
            session, forms, ("city_district",), broad=True
        )
        near_districts = [
            c for c in districts if _min_dist_km(c.lon, c.lat, anchor_points) <= district_radius_km
        ]
        if near_districts:
            return near_districts
        return await self._fetch_compound_settlement_candidates(
            session, forms, anchor_points, radius_km=radius_km
        )

    async def _fetch_candidates_for_place(
        self,
        session: AsyncSession,
        place: PlaceInput,
        parent_norms: list[str],
        default: _SourceDefault,
        parent_cands: list[Candidate],
    ) -> list[Candidate]:
        forms = query_forms(place.name, place.kind)
        if not forms:
            return []
        primary_levels = KIND_TO_LEVELS.get(place.kind, ("settlement",))
        if place.kind in _STREET_KINDS:
            return await self._street_landmark_candidates(
                session, place, forms, primary_levels, parent_norms, default.oblast_code
            )
        if place.kind == "city_district" and (parent_norms or default.oblast_code):
            return await self._city_district_candidates(
                session, forms, primary_levels, parent_norms, parent_cands, default
            )
        return await self._admin_candidates(session, place, forms, primary_levels)

    async def _street_landmark_candidates(
        self,
        session: AsyncSession,
        place: PlaceInput,
        forms: list[str],
        primary_levels: tuple[str, ...],
        parent_norms: list[str],
        default_oblast_code: str | None,
    ) -> list[Candidate]:
        # Filter in SQL so LIMIT doesn't chop off the right city on super common street names.
        cands = await self._fetch_exact_candidates(
            session,
            forms,
            primary_levels,
            parent_norms=parent_norms or None,
            oblast_code=None if parent_norms else default_oblast_code,
        )
        if cands:
            return cands
        token_levels = (
            ("street", "landmark") if place.kind == "street" else ("landmark", "city_district")
        )
        cands = await self._fetch_landmark_token_candidates(
            session, place.name, parent_norms, levels=token_levels
        )
        if cands:
            return cands
        trigram_q = forms[-1] if place.kind == "street" and len(forms) > 1 else forms[0]
        trigram = await self._fetch_trigram_candidates(
            session,
            trigram_q,
            primary_levels,
            threshold=0.55,
            parent_norms=parent_norms or None,
            oblast_code=None if parent_norms else default_oblast_code,
        )
        if not parent_norms and default_oblast_code:
            trigram = [c for c in trigram if c.similarity >= 0.72]
            if not trigram and place.kind == "landmark":
                # Nothing in the channel's default city, so allow a unique exact match elsewhere.
                unique = await self._unique_exact_elsewhere(session, forms, primary_levels)
                if unique:
                    return unique
        elif not parent_norms:
            trigram = [c for c in trigram if c.similarity >= 0.75]
        return trigram

    async def _city_district_candidates(
        self,
        session: AsyncSession,
        forms: list[str],
        primary_levels: tuple[str, ...],
        parent_norms: list[str],
        parent_cands: list[Candidate],
        default: _SourceDefault,
    ) -> list[Candidate]:
        # Scope to the parent (or channel default) so an unindexed neighborhood falls back to
        # that city instead of jumping to a same-named district in another city.
        effective_parents = (
            list(dict.fromkeys([*parent_norms, *(c.name_norm for c in parent_cands)]))
            if parent_norms
            else None
        )
        scoped_oblast = None if effective_parents else default.oblast_code

        cands = await self._fetch_exact_candidates(
            session,
            forms,
            primary_levels,
            parent_norms=effective_parents,
            oblast_code=scoped_oblast,
        )
        if cands:
            return cands

        cands = await self._fetch_exact_candidates(
            session,
            forms,
            ("settlement", "raion"),
            broad=True,
            parent_norms=effective_parents,
            oblast_code=scoped_oblast,
        )
        if cands:
            return cands

        # Only match landmarks (like metro stations) on exact canonical names so an old
        # station alias doesn't hijack a neighborhood name.
        form_set = set(forms)
        lm_cands = await self._fetch_exact_candidates(
            session,
            forms,
            ("landmark",),
            broad=True,
            parent_norms=effective_parents,
            oblast_code=scoped_oblast,
        )
        lm_exact = [c for c in lm_cands if c.name_norm in form_set]
        if lm_exact:
            return lm_exact

        cands = await self._fetch_trigram_candidates(
            session,
            forms[0],
            primary_levels,
            threshold=0.60,
            parent_norms=effective_parents,
            oblast_code=scoped_oblast,
        )
        if cands:
            return cands

        # Suburbs labeled city_district with parent "Київ" actually live in Kyiv Oblast and
        # don't have "київ" in parent_names_norm, so check settlements close to the parent.
        default_city = default.city
        suburb_anchors = parent_cands or ([default_city] if default_city is not None else [])
        if suburb_anchors:
            suburb_points = _points(suburb_anchors)
            suburb_cands = await self._fetch_exact_candidates(
                session, forms, ("settlement",), broad=True
            )
            if suburb_cands:
                near = [
                    c for c in suburb_cands if _min_dist_km(c.lon, c.lat, suburb_points) <= 25.0
                ]
                if near:
                    return near
            compound_suburbs = await self._fetch_compound_settlement_candidates(
                session, forms, suburb_points, radius_km=25.0
            )
            if compound_suburbs:
                return compound_suburbs

        if not effective_parents and default.oblast_code:
            # Not in the default city, so allow a single exact canonical match elsewhere
            # (skip alt-name matches so we don't accidentally grab another city's district).
            unique = await self._unique_exact_elsewhere(session, forms, primary_levels)
            if unique:
                return unique

        return []

    async def _unique_exact_elsewhere(
        self, session: AsyncSession, forms: list[str], levels: tuple[str, ...]
    ) -> list[Candidate]:
        """
        Return the single unscoped canonical-name match, or an empty list if ambiguous/missing.
        """
        form_set = set(forms)
        unscoped = await self._fetch_exact_candidates(session, forms, levels)
        exact_only = [c for c in unscoped if c.name_norm in form_set]
        return exact_only if len(exact_only) == 1 else []

    async def _admin_candidates(
        self,
        session: AsyncSession,
        place: PlaceInput,
        forms: list[str],
        primary_levels: tuple[str, ...],
    ) -> list[Candidate]:
        cands = await self._fetch_exact_candidates(session, forms, primary_levels)
        if cands:
            return cands

        broad_levels = BROAD_LEVELS.get(place.kind, primary_levels)
        if broad_levels != primary_levels:
            cands = await self._fetch_exact_candidates(session, forms, broad_levels, broad=True)
            if cands:
                return cands

        cands = await self._fetch_trigram_candidates(
            session, forms[0], primary_levels, threshold=0.60
        )
        if cands:
            return cands
        if broad_levels != primary_levels:
            return await self._fetch_trigram_candidates(
                session, forms[0], broad_levels, threshold=0.65
            )
        return []

    async def _resolve_parent_hint(
        self, session: AsyncSession, parent_name: str
    ) -> list[Candidate]:
        forms = query_forms(parent_name, None)
        cands = await self._fetch_exact_candidates(
            session, forms, ("oblast", "raion", "hromada", "settlement")
        )
        # Prefer admin units and cities over tiny same-named villages (м. Київ vs с. Київ).
        major = [c for c in cands if c.katottg_category in _PARENT_HINT_CATEGORIES]
        return major if major else cands

    async def _place_hints(self, session: AsyncSession, place: PlaceInput) -> _PlaceHints:
        if not place.parent:
            return _PlaceHints(parent_forms=[], parent_oblast_codes=set(), parent_cands=[])
        forms = query_forms(place.parent, None)
        cands = await self._resolve_parent_hint(session, place.parent)
        return _PlaceHints(
            parent_forms=forms,
            parent_oblast_codes={c.oblast_code for c in cands if c.oblast_code is not None},
            parent_cands=cands,
        )

    async def _source_default(
        self, session: AsyncSession, ctx: ResolutionContext
    ) -> _SourceDefault:
        if not ctx.source_default_region_code:
            return _SourceDefault()
        region = await self.lookup_region_by_code(session, ctx.source_default_region_code)
        if region is None:
            return _SourceDefault()
        return _SourceDefault(region=region, oblast_code=region.oblast_code or region.katottg_code)

    async def _local_settlement_fallback(
        self,
        session: AsyncSession,
        place: PlaceInput,
        cands: list[Candidate],
        hints: _PlaceHints,
        anchors: _PostAnchors,
        default: _SourceDefault,
    ) -> tuple[Candidate, DisambiguationMethod, int] | None:
        """Fall back to a nearby city district or compound-name settlement when no candidate is
        local.

        Returns the picked candidate, the disambiguation method, and the local candidate count.
        """
        local_anchors: _Anchors = []
        local_disambig: DisambiguationMethod | None = None
        local_radius_km = 45.0
        far_threshold_km = 100.0
        if hints.parent_cands and not _filter_by_parent(
            cands, hints.parent_forms, hints.parent_oblast_codes
        ):
            local_anchors = _points(hints.parent_cands)
            local_disambig = "parent_match"
            far_threshold_km = 80.0
        elif not place.parent and anchors.points:
            local_anchors = anchors.points
            local_disambig = "post_proximity"
        elif not place.parent and default.region is not None:
            local_anchors = _points([default.region])
            local_disambig = "source_default"
            local_radius_km = 40.0
            far_threshold_km = 80.0

        if not local_anchors or local_disambig is None:
            return None
        no_local_exact = not cands or (
            all(c.katottg_category not in _MAJOR_CATEGORIES for c in cands)
            and min(_min_dist_km(c.lon, c.lat, local_anchors) for c in cands) > far_threshold_km
        )
        if not no_local_exact:
            return None
        local_cands = await self._fetch_local_settlement_fallbacks(
            session,
            query_forms(place.name, place.kind),
            local_anchors,
            radius_km=local_radius_km,
        )
        if not local_cands:
            return None
        winner = _pick_local_fallback(local_cands, local_anchors)
        return winner, local_disambig, len(local_cands)

    async def _resolve_places(
        self,
        session: AsyncSession,
        places: list[PlaceInput],
        ctx: ResolutionContext,
    ) -> dict[str, ResolvedPlace]:
        if not places:
            return {}

        default = await self._source_default(session, ctx)
        hints: dict[str, _PlaceHints] = {}
        cand_map: dict[str, list[Candidate]] = {}
        for p in places:
            h = await self._place_hints(session, p)
            hints[p.id] = h
            cand_map[p.id] = await self._fetch_candidates_for_place(
                session, p, h.parent_forms, default, h.parent_cands
            )

        # Pass 1: lock in unambiguous places to use as anchors.
        resolved: dict[str, ResolvedPlace] = {}
        anchors = _PostAnchors()
        for p in places:
            cands = cand_map[p.id]
            h = hints[p.id]
            if len(cands) == 1:
                only = cands[0]
                if not _defer_single_match(p, only, h, default, len(places)):
                    resolved[p.id] = _to_resolved_place(p, only, "unique", 1)
                    anchors.record(only)
            elif len(cands) > 1 and h.has_parent:
                narrowed = _filter_by_parent(cands, h.parent_forms, h.parent_oblast_codes)
                if len(narrowed) == 1:
                    resolved[p.id] = _to_resolved_place(p, narrowed[0], "parent_match", len(cands))
                    anchors.record(narrowed[0])
            elif len(cands) > 1 and p.kind == "settlement":
                # Let a unique big city act as an anchor even if some village shares its name;
                # we'll still disambiguate the place itself in pass 2.
                major = [
                    c
                    for c in cands
                    if c.katottg_category in _CITY_CATEGORIES and (c.population or 0) >= 80_000
                ]
                if len(major) == 1 and not h.parent_forms:
                    anchors.record(major[0])

        # Pass 2: resolve the remaining places using our anchors and context.
        for p in places:
            if p.id in resolved:
                continue
            cands = cand_map[p.id]
            h = hints[p.id]
            if p.kind == "settlement":
                local = await self._local_settlement_fallback(
                    session, p, cands, h, anchors, default
                )
                if local is not None:
                    winner, local_disambig, local_count = local
                    resolved[p.id] = _to_resolved_place(p, winner, local_disambig, local_count)
                    anchors.record(winner)
                    continue
            if cands:
                winner, disambig = _disambiguate(p, cands, h, anchors, ctx, default)
                resolved[p.id] = _to_resolved_place(p, winner, disambig, len(cands))
                anchors.record(winner)
                continue
            resolved[p.id] = _parent_or_default_fallback(p, h, default)

        return resolved
