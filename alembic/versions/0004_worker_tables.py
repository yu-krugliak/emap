"""worker tables: events, event_messages, message_analyses, model_calls + NOTIFY trigger

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENTS_NOTIFY_FN = """
CREATE FUNCTION events_notify_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify(
        'events_changed',
        json_build_object(
            'op', TG_OP,
            'event_id', NEW.id,
            'trust', NEW.trust,
            'is_expired', NEW.is_expired
        )::text
    );
    RETURN NULL;
END
$$;
"""

EVENTS_TRIGGER = """
CREATE TRIGGER events_notify_changed
AFTER INSERT OR UPDATE ON events
FOR EACH ROW EXECUTE FUNCTION events_notify_changed();
"""


def upgrade() -> None:
    op.create_index(
        "ix_raw_messages_status_processing_locked",
        "raw_messages",
        ["locked_at"],
        unique=False,
        postgresql_where=sa.text("status = 'processing'"),
    )
    op.create_index(
        "ix_raw_messages_source_published",
        "raw_messages",
        ["source_id", "published_at"],
        unique=False,
    )

    op.create_table(
        "events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("threat_subtype", sa.Text(), nullable=False),
        sa.Column("severity", sa.Text(), nullable=False),
        sa.Column("trust", sa.Numeric(4, 3), nullable=False),
        sa.Column("is_expired", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("impact", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("region_katottg_code", sa.Text(), nullable=True),
        sa.Column("oblast_code", sa.Text(), nullable=True),
        sa.Column("geometry_kind", sa.Text(), nullable=False),
        sa.Column("vector_mode", sa.Text(), nullable=True),
        sa.Column(
            "geometry",
            geoalchemy2.Geometry(geometry_type="GEOMETRY", srid=4326, spatial_index=False),
            nullable=True,
        ),
        sa.Column(
            "centroid",
            geoalchemy2.Geometry(geometry_type="POINT", srid=4326, spatial_index=False),
            nullable=True,
        ),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "category IN ('air_alert', 'drone', 'missile', 'kab', 'fire', 'infrastructure', "
            "'natural', 'technogenic', 'transport', 'other')",
            name=op.f("ck_events_category"),
        ),
        sa.CheckConstraint(
            "severity IN ('object', 'local', 'regional', 'state')",
            name=op.f("ck_events_severity"),
        ),
        sa.CheckConstraint(
            "geometry_kind IN ('locus', 'vector', 'country')",
            name=op.f("ck_events_geometry_kind"),
        ),
        sa.CheckConstraint(
            "trust >= 0 AND trust <= 1",
            name=op.f("ck_events_trust_range"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_events")),
    )
    op.create_index(
        "ix_events_active_category_expires",
        "events",
        ["category", "expires_at"],
        unique=False,
        postgresql_where=sa.text("is_expired = false"),
    )
    op.create_index("ix_events_started_at_trust", "events", ["started_at", "trust"], unique=False)
    op.create_index(
        "ix_events_category_last_seen", "events", ["category", "last_seen_at"], unique=False
    )
    op.create_index("ix_events_oblast_code", "events", ["oblast_code"], unique=False)
    op.create_index(
        "ix_events_geometry_gist", "events", ["geometry"], unique=False, postgresql_using="gist"
    )
    op.create_index(
        "ix_events_centroid_gist", "events", ["centroid"], unique=False, postgresql_using="gist"
    )

    op.create_table(
        "event_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("event_id", sa.BigInteger(), nullable=False),
        sa.Column("raw_message_id", sa.BigInteger(), nullable=False),
        sa.Column("feature_index", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("text_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('primary', 'corroboration', 'official_confirmation', 'edit_update')",
            name=op.f("ck_event_messages_role"),
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["events.id"],
            name=op.f("fk_event_messages_event_id_events"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["raw_message_id"],
            ["raw_messages.id"],
            name=op.f("fk_event_messages_raw_message_id_raw_messages"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_event_messages")),
        sa.UniqueConstraint(
            "event_id",
            "raw_message_id",
            "feature_index",
            name=op.f("uq_event_messages_event_id_raw_message_id_feature_index"),
        ),
    )
    op.create_index(
        "ix_event_messages_raw_message_id", "event_messages", ["raw_message_id"], unique=False
    )

    op.create_table(
        "message_analyses",
        sa.Column("raw_message_id", sa.BigInteger(), nullable=False),
        sa.Column("text_version", sa.Integer(), nullable=False),
        sa.Column("is_relevant", sa.Boolean(), nullable=False),
        sa.Column("relevance_score", sa.Numeric(5, 4), nullable=False),
        sa.Column("extracted_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "resolved_oblast_codes",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column(
            "resolved_points",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("primary_category", sa.Text(), nullable=True),
        sa.Column("primary_threat", sa.Text(), nullable=True),
        sa.Column("uncertainty_detected", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "relevance_score >= 0 AND relevance_score <= 1",
            name=op.f("ck_message_analyses_relevance_score_range"),
        ),
        sa.ForeignKeyConstraint(
            ["raw_message_id"],
            ["raw_messages.id"],
            name=op.f("fk_message_analyses_raw_message_id_raw_messages"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("raw_message_id", "text_version", name=op.f("pk_message_analyses")),
    )

    op.create_table(
        "model_calls",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("raw_message_id", sa.BigInteger(), nullable=False),
        sa.Column("text_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("stage", sa.Text(), nullable=False),
        sa.Column("model_id", sa.Text(), nullable=False),
        sa.Column("prompt_hash", sa.Text(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(10, 6), nullable=True),
        sa.Column("probabilities", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "stage IN ('relevance', 'extraction')",
            name=op.f("ck_model_calls_stage"),
        ),
        sa.CheckConstraint(
            "status IN ('ok', 'error', 'timeout')",
            name=op.f("ck_model_calls_status"),
        ),
        sa.ForeignKeyConstraint(
            ["raw_message_id"],
            ["raw_messages.id"],
            name=op.f("fk_model_calls_raw_message_id_raw_messages"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_calls")),
    )
    op.create_index(
        "ix_model_calls_raw_message_id", "model_calls", ["raw_message_id"], unique=False
    )
    op.create_index(
        "ix_model_calls_model_stage_created",
        "model_calls",
        ["model_id", "stage", "created_at"],
        unique=False,
    )

    op.execute(EVENTS_NOTIFY_FN)
    op.execute(EVENTS_TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS events_notify_changed ON events")
    op.execute("DROP FUNCTION IF EXISTS events_notify_changed()")
    op.drop_index("ix_model_calls_model_stage_created", table_name="model_calls")
    op.drop_index("ix_model_calls_raw_message_id", table_name="model_calls")
    op.drop_table("model_calls")
    op.drop_table("message_analyses")
    op.drop_index("ix_event_messages_raw_message_id", table_name="event_messages")
    op.drop_table("event_messages")
    op.drop_index("ix_events_centroid_gist", table_name="events")
    op.drop_index("ix_events_geometry_gist", table_name="events")
    op.drop_index("ix_events_oblast_code", table_name="events")
    op.drop_index("ix_events_category_last_seen", table_name="events")
    op.drop_index("ix_events_started_at_trust", table_name="events")
    op.drop_index("ix_events_active_category_expires", table_name="events")
    op.drop_table("events")
    op.drop_index("ix_raw_messages_source_published", table_name="raw_messages")
    op.drop_index("ix_raw_messages_status_processing_locked", table_name="raw_messages")
