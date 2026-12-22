"""Shared data models and stage protocols passed around inside the worker."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from emap.db.models import EventCategory, ModelCallStage, ModelCallStatus
from emap.gazetteer.schemas import GeoExtractionInput, ResolutionContext, ResolvedPost


@dataclass(frozen=True, slots=True)
class ClaimedMessage:
    """A ``raw_messages`` row that a worker has claimed to process."""

    id: int
    source_id: int
    external_id: int
    text: str
    text_version: int
    published_at: datetime
    edited_at: datetime | None
    received_at: datetime
    reply_to_external_id: int | None
    fwd_from_peer_id: int | None
    fwd_from_msg_id: int | None
    grouped_id: int | None
    origin: str
    attempts: int


@dataclass(frozen=True, slots=True)
class SourceInfo:
    id: int
    name: str
    tg_username: str | None
    is_official: bool
    trust: Decimal
    default_region_code: str | None
    default_city_name: str | None = None
    description: str | None = None


@dataclass(frozen=True, slots=True)
class ReplyContextItem:
    """Single message in a reply chain (ordered nearest parent first)."""

    raw_message_id: int
    external_id: int
    text: str
    published_at: datetime
    primary_category: EventCategory | None = None
    primary_threat: str | None = None
    oblast_codes: tuple[str, ...] = ()
    points: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True, slots=True)
class RecentContextItem:
    """Recently analyzed relevant post from the same channel."""

    raw_message_id: int
    published_at: datetime
    primary_category: EventCategory | None = None
    primary_threat: str | None = None
    oblast_codes: tuple[str, ...] = ()
    points: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True, slots=True)
class MessageContext:
    source: SourceInfo
    reply_chain: tuple[ReplyContextItem, ...] = ()
    recent_items: tuple[RecentContextItem, ...] = ()

    @property
    def channel_label(self) -> str:
        """Display name for the channel, falling back to its @username."""
        src = self.source
        return src.name or (f"@{src.tg_username}" if src.tg_username else "channel")

    @property
    def immediate_reply_text(self) -> str | None:
        return self.reply_chain[0].text if self.reply_chain else None

    def to_resolution_context(self) -> ResolutionContext:
        reply_oblasts: list[str] = []
        reply_points: list[tuple[float, float]] = []
        for item in self.reply_chain:
            for code in item.oblast_codes:
                if code not in reply_oblasts:
                    reply_oblasts.append(code)
            reply_points.extend(item.points)

        return ResolutionContext(
            source_default_region_code=self.source.default_region_code,
            reply_oblast_codes=reply_oblasts,
            reply_points=reply_points,
        )


@dataclass(frozen=True, slots=True)
class ModelCallRecord:
    """Audit record for a single model HTTP call, saved to ``model_calls``."""

    stage: ModelCallStage
    model_id: str
    prompt_hash: str
    latency_ms: int
    status: ModelCallStatus
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: Decimal | None = None
    probabilities: dict[str, Any] | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RelevanceResult:
    is_relevant: bool
    score: float
    military_prob: float
    civilian_prob: float
    call: ModelCallRecord


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    extraction: GeoExtractionInput
    uncertainty_detected: bool
    call: ModelCallRecord


@dataclass(frozen=True, slots=True)
class PreparedFeature:
    """Resolved feature ready to be saved as a map event."""

    feature_index: int
    category: EventCategory
    threat_subtype: str
    impact: bool
    geometry_kind: str
    region_katottg_code: str | None
    oblast_code: str | None
    primary_lat: float | None
    primary_lon: float | None
    geometry_wkt: str | None
    centroid_wkt: str | None
    vector_mode: str | None
    bearing_deg: float | None = None
    place_names: tuple[str, ...] = ()
    inherited_category: bool = False
    inherited_region: bool = False


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """Single message's evidence entry fed into the credibility scorer."""

    raw_message_id: int
    source_id: int
    is_official: bool
    source_trust: Decimal
    published_at: datetime
    fwd_from_peer_id: int | None
    fwd_from_msg_id: int | None
    threat_subtype: str | None
    oblast_code: str | None
    uncertainty_detected: bool


@dataclass(frozen=True, slots=True)
class CredibilityResult:
    """Score in [0.000, 1.000], where 1.000 is strictly reserved for official sources."""

    trust: Decimal
    independent_sources: int
    factors: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AggregationOutcome:
    event_id: int
    created: bool
    trust: Decimal
    is_expired: bool


@dataclass(frozen=True, slots=True)
class LinkedMessageInfo:
    """Source info for one ``event_messages`` link, used when counting independent sources."""

    raw_message_id: int
    source_id: int
    is_official: bool
    source_trust: Decimal
    published_at: datetime
    fwd_from_peer_id: int | None
    fwd_from_msg_id: int | None


@dataclass(frozen=True, slots=True)
class MergePassResult:
    """Summary of one merge pass: how many pending rows we checked and how many merged."""

    checked: int = 0
    merged: int = 0


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
    raw_message_id: int
    # one of "event_created", "event_updated", "skipped", "requeued", "retried", "failed"
    result: str
    events: tuple[AggregationOutcome, ...] = ()
    relevance_score: float = 0.0


class RelevanceClassifier(Protocol):
    async def classify(
        self, msg: ClaimedMessage, ctx: MessageContext
    ) -> tuple[RelevanceResult, list[ModelCallRecord]]: ...


class StructuredExtractor(Protocol):
    async def extract(
        self, msg: ClaimedMessage, ctx: MessageContext
    ) -> tuple[ExtractionResult, list[ModelCallRecord]]: ...


class PlaceResolver(Protocol):
    async def resolve_post(
        self, extraction: GeoExtractionInput, context: ResolutionContext | None = None
    ) -> ResolvedPost: ...
