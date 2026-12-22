"""SQLAlchemy table models.

These define the schema for Alembic migrations. The repository layer queries their
``__table__`` objects with SQLAlchemy Core rather than ORM sessions.
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from geoalchemy2 import Geometry
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    Numeric,
    SmallInteger,
    Text,
    UniqueConstraint,
    false,
    func,
    true,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Consistent constraint names so Alembic autogenerate and downgrades stay predictable.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_N_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Origin(StrEnum):
    """Where a raw message came from."""

    LIVE = "live"
    BACKFILL = "backfill"
    REPLAY = "replay"


class Status(StrEnum):
    """Queue status for a raw message (managed by the worker once inserted)."""

    NEW = "new"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


def _in_list(column: str, enum: type[StrEnum]) -> str:
    values = ", ".join(f"'{member.value}'" for member in enum)
    return f"{column} IN ({values})"


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (CheckConstraint("trust >= 0 AND trust <= 1", name="trust_range"),)

    id: Mapped[int] = mapped_column(SmallInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, server_default="telegram")
    # Just for display/links (t.me/<username>/<id>); usernames can change anytime.
    tg_username: Mapped[str | None] = mapped_column(Text)
    # Marked peer ID (-100...), which is the stable identifier. Stays null until `check` resolves
    # it.
    tg_peer_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    is_official: Mapped[bool] = mapped_column(server_default=false())
    trust: Mapped[Decimal] = mapped_column(Numeric(3, 2))
    # КАТОТТГ code for single-oblast channels (FK to gazetteer comes later).
    default_region_code: Mapped[str | None] = mapped_column(Text)
    # Short note on the channel's scope for the relevance classifier (never passed to geo
    # extraction).
    description: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(server_default=true())
    allow_deletion: Mapped[bool] = mapped_column(server_default=false())
    # Highest message ID we've confirmed has no gaps before it.
    backfill_cursor: Mapped[int | None] = mapped_column(BigInteger)
    # Last time the backfiller verified the cursor, even on passes that found nothing new.
    backfill_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class RawMessage(Base):
    __tablename__ = "raw_messages"
    __table_args__ = (
        UniqueConstraint("source_id", "external_id"),
        CheckConstraint(_in_list("origin", Origin), name="origin"),
        CheckConstraint(_in_list("status", Status), name="status"),
        # Keeps worker claim queries scanning only queued rows.
        Index("ix_raw_messages_status_new", "id", postgresql_where=sql_text("status = 'new'")),
        # Keeps the lease reaper scanning only rows currently locked in processing.
        Index(
            "ix_raw_messages_status_processing_locked",
            "locked_at",
            postgresql_where=sql_text("status = 'processing'"),
        ),
        # Speeds up per-channel recent-context lookups.
        Index("ix_raw_messages_source_published", "source_id", "published_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    source_id: Mapped[int] = mapped_column(
        SmallInteger, ForeignKey("sources.id", ondelete="RESTRICT")
    )
    external_id: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text)
    text_version: Mapped[int] = mapped_column(Integer, server_default="1")
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set by the listener as soon as the update arrives so we capture batching delay too.
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reply_to_external_id: Mapped[int | None] = mapped_column(BigInteger)
    fwd_from_peer_id: Mapped[int | None] = mapped_column(BigInteger)
    fwd_from_msg_id: Mapped[int | None] = mapped_column(BigInteger)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    origin: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=Status.NEW.value)
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class GazetteerLevel(StrEnum):
    """Place granularity level in the gazetteer (matches the geo extraction schema)."""

    OBLAST = "oblast"
    RAION = "raion"
    HROMADA = "hromada"
    SETTLEMENT = "settlement"
    CITY_DISTRICT = "city_district"
    STREET = "street"
    LANDMARK = "landmark"
    ROAD = "road"
    WATER = "water"
    FOREIGN = "foreign"


class Gazetteer(Base):
    """
    Admin units (КАТОТТГ) and geographic features (OSM + curated seeds) used for geo resolution.
    """

    __tablename__ = "gazetteer"
    __table_args__ = (
        CheckConstraint(_in_list("level", GazetteerLevel), name="level"),
        Index("ix_gazetteer_name_norm", "name_norm"),
        Index("ix_gazetteer_level_name_norm", "level", "name_norm"),
        Index("ix_gazetteer_oblast_code", "oblast_code"),
        Index("ix_gazetteer_parent_id", "parent_id"),
        Index("ix_gazetteer_osm", "osm_type", "osm_id"),
        Index(
            "ix_gazetteer_alt_names_norm_gin",
            "alt_names_norm",
            postgresql_using="gin",
        ),
        Index(
            "ix_gazetteer_name_norm_trgm",
            "name_norm",
            postgresql_using="gin",
            postgresql_ops={"name_norm": "gin_trgm_ops"},
        ),
        Index("ix_gazetteer_centroid_gist", "centroid", postgresql_using="gist"),
        Index("ix_gazetteer_geometry_gist", "geometry", postgresql_using="gist"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    # Official КАТОТТГ code (UA...). Null for non-admin OSM and seed rows.
    katottg_code: Mapped[str | None] = mapped_column(Text, unique=True)
    # КАТОТТГ category letter: O, K, P, H, M, T, C, X, or B.
    katottg_category: Mapped[str | None] = mapped_column(Text)
    osm_type: Mapped[str | None] = mapped_column(Text)
    osm_id: Mapped[int | None] = mapped_column(BigInteger)
    level: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    name_norm: Mapped[str] = mapped_column(Text)
    alt_names: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=sql_text("'{}'::text[]")
    )
    alt_names_norm: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=sql_text("'{}'::text[]")
    )
    parent_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("gazetteer.id", ondelete="SET NULL")
    )
    oblast_code: Mapped[str | None] = mapped_column(Text)
    parent_names_norm: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=sql_text("'{}'::text[]")
    )
    population: Mapped[int | None] = mapped_column(Integer)
    centroid: Mapped[Any] = mapped_column(
        Geometry(geometry_type="POINT", srid=4326, spatial_index=False)
    )
    geometry: Mapped[Any] = mapped_column(
        Geometry(geometry_type="GEOMETRY", srid=4326, spatial_index=False)
    )
    source: Mapped[str] = mapped_column(Text, server_default="katottg+osm")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class EventCategory(StrEnum):
    """Categories of events displayed on the map."""

    AIR_ALERT = "air_alert"
    DRONE = "drone"
    MISSILE = "missile"
    KAB = "kab"
    FIRE = "fire"
    INFRASTRUCTURE = "infrastructure"
    NATURAL = "natural"
    TECHNOGENIC = "technogenic"
    TRANSPORT = "transport"
    OTHER = "other"


class EventSeverity(StrEnum):
    """Rough geographic scale of an emergency."""

    OBJECT = "object"
    LOCAL = "local"
    REGIONAL = "regional"
    STATE = "state"


class EventGeometryKind(StrEnum):
    """Shape kind used to draw an event on the map."""

    LOCUS = "locus"
    VECTOR = "vector"
    COUNTRY = "country"


class EventMessageRole(StrEnum):
    """What role a raw message played in creating or updating an event."""

    PRIMARY = "primary"
    CORROBORATION = "corroboration"
    OFFICIAL_CONFIRMATION = "official_confirmation"
    EDIT_UPDATE = "edit_update"


class ModelCallStage(StrEnum):
    """Which pipeline stage made the model call."""

    RELEVANCE = "relevance"
    EXTRACTION = "extraction"


class ModelCallStatus(StrEnum):
    """Result status of a single model call."""

    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"


class Event(Base):
    """An emergency event rendered on the map."""

    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint(_in_list("category", EventCategory), name="category"),
        CheckConstraint(_in_list("severity", EventSeverity), name="severity"),
        CheckConstraint(_in_list("geometry_kind", EventGeometryKind), name="geometry_kind"),
        CheckConstraint("trust >= 0 AND trust <= 1", name="trust_range"),
        Index(
            "ix_events_active_category_expires",
            "category",
            "expires_at",
            postgresql_where=sql_text("is_expired = false"),
        ),
        Index("ix_events_started_at_trust", "started_at", "trust"),
        Index("ix_events_category_last_seen", "category", "last_seen_at"),
        Index("ix_events_oblast_code", "oblast_code"),
        Index("ix_events_geometry_gist", "geometry", postgresql_using="gist"),
        Index("ix_events_centroid_gist", "centroid", postgresql_using="gist"),
        # Lets EventMerger scan only newly inserted events that haven't been checked yet.
        Index(
            "ix_events_merge_pending",
            "merge_key",
            "id",
            postgresql_where=sql_text("merge_checked_at IS NULL"),
        ),
        Index("ix_events_merge_key_last_seen", "merge_key", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    category: Mapped[str] = mapped_column(Text)
    threat_subtype: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(Text)
    # Trust score from 0.000 to 1.000 (1.000 = official, anything below = unofficial).
    trust: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    is_expired: Mapped[bool] = mapped_column(server_default=false())
    impact: Mapped[bool] = mapped_column(server_default=false())
    region_katottg_code: Mapped[str | None] = mapped_column(Text)
    oblast_code: Mapped[str | None] = mapped_column(Text)
    geometry_kind: Mapped[str] = mapped_column(Text)
    vector_mode: Mapped[str | None] = mapped_column(Text)
    geometry: Mapped[Any | None] = mapped_column(
        Geometry(geometry_type="GEOMETRY", srid=4326, spatial_index=False),
        nullable=True,
    )
    centroid: Mapped[Any | None] = mapped_column(
        Geometry(geometry_type="POINT", srid=4326, spatial_index=False),
        nullable=True,
    )
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=sql_text("'{}'::jsonb"))
    # Trigger-maintained SHA-256 key for exact (threat, place, vector) deduplication.
    merge_key: Mapped[str] = mapped_column(Text, server_default="")
    # Stays null until EventMerger checks the row (merged duplicates get deleted).
    merge_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class EventMessage(Base):
    """Join table linking events to the raw messages that back them."""

    __tablename__ = "event_messages"
    __table_args__ = (
        UniqueConstraint("event_id", "raw_message_id", "feature_index"),
        CheckConstraint(_in_list("role", EventMessageRole), name="role"),
        Index("ix_event_messages_raw_message_id", "raw_message_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    event_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("events.id", ondelete="CASCADE"))
    raw_message_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("raw_messages.id", ondelete="CASCADE")
    )
    feature_index: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    text_version: Mapped[int] = mapped_column(Integer, server_default="1")
    role: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MessageAnalysis(Base):
    """Saved pipeline output per message version, reused as context for later posts."""

    __tablename__ = "message_analyses"
    __table_args__ = (
        CheckConstraint(
            "relevance_score >= 0 AND relevance_score <= 1", name="relevance_score_range"
        ),
    )

    raw_message_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("raw_messages.id", ondelete="CASCADE"), primary_key=True
    )
    text_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    is_relevant: Mapped[bool] = mapped_column()
    relevance_score: Mapped[Decimal] = mapped_column(Numeric(5, 4))
    extracted_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    resolved_oblast_codes: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=sql_text("'{}'::text[]")
    )
    resolved_points: Mapped[list[list[float]]] = mapped_column(
        JSONB, server_default=sql_text("'[]'::jsonb")
    )
    primary_category: Mapped[str | None] = mapped_column(Text, nullable=True)
    primary_threat: Mapped[str | None] = mapped_column(Text, nullable=True)
    uncertainty_detected: Mapped[bool] = mapped_column(server_default=false())
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class FeedbackType(StrEnum):
    """Kinds of feedback a map user can submit."""

    GEO_ERROR = "geo_error"
    WRONG_CATEGORY = "wrong_category"
    NEW_SOURCE = "new_source"
    OTHER = "other"


class Feedback(Base):
    """User-submitted feedback from the map UI. Intentionally stores no author metadata (no IP, user
    agent, or account).
    """

    __tablename__ = "feedback"
    __table_args__ = (
        CheckConstraint(_in_list("type", FeedbackType), name="type"),
        CheckConstraint("char_length(description) BETWEEN 10 AND 2000", name="description_length"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    type: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    event_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("events.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ModelCall(Base):
    """Audit log recording every external model call."""

    __tablename__ = "model_calls"
    __table_args__ = (
        CheckConstraint(_in_list("stage", ModelCallStage), name="stage"),
        CheckConstraint(_in_list("status", ModelCallStatus), name="status"),
        Index("ix_model_calls_raw_message_id", "raw_message_id"),
        Index("ix_model_calls_model_stage_created", "model_id", "stage", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    raw_message_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("raw_messages.id", ondelete="CASCADE")
    )
    text_version: Mapped[int] = mapped_column(Integer, server_default="1")
    stage: Mapped[str] = mapped_column(Text)
    model_id: Mapped[str] = mapped_column(Text)
    prompt_hash: Mapped[str] = mapped_column(Text)
    latency_ms: Mapped[int] = mapped_column(Integer)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 6), nullable=True)
    probabilities: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
