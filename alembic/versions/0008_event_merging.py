"""event merging: merge_key, merge_checked_at, triggers and NOTIFY events_inserted

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENTS_COMPUTE_MERGE_KEY_FN = """
CREATE FUNCTION events_compute_merge_key(
    p_category text,
    p_threat_subtype text,
    p_impact boolean,
    p_geometry_kind text,
    p_region_katottg_code text,
    p_oblast_code text,
    p_vector_mode text,
    p_geometry geometry,
    p_centroid geometry,
    p_details jsonb
) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT encode(
        sha256(
            convert_to(
                jsonb_build_array(
                    p_category,
                    p_threat_subtype,
                    p_impact,
                    p_geometry_kind,
                    p_region_katottg_code,
                    p_oblast_code,
                    p_vector_mode,
                    CASE
                        WHEN p_details IS NOT NULL
                             AND jsonb_typeof(p_details -> 'bearing_deg') = 'number'
                        THEN (p_details ->> 'bearing_deg')::double precision
                        ELSE NULL
                    END,
                    encode(ST_AsEWKB(p_geometry, 'ndr'), 'hex'),
                    encode(ST_AsEWKB(p_centroid, 'ndr'), 'hex')
                )::text,
                'UTF8'
            )
        ),
        'hex'
    );
$$;
"""

EVENTS_SET_MERGE_KEY_FN = """
CREATE FUNCTION events_set_merge_key() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' OR (
        NEW.category IS DISTINCT FROM OLD.category
        OR NEW.threat_subtype IS DISTINCT FROM OLD.threat_subtype
        OR NEW.impact IS DISTINCT FROM OLD.impact
        OR NEW.geometry_kind IS DISTINCT FROM OLD.geometry_kind
        OR NEW.region_katottg_code IS DISTINCT FROM OLD.region_katottg_code
        OR NEW.oblast_code IS DISTINCT FROM OLD.oblast_code
        OR NEW.vector_mode IS DISTINCT FROM OLD.vector_mode
        OR (NEW.details -> 'bearing_deg') IS DISTINCT FROM (OLD.details -> 'bearing_deg')
        OR ST_AsEWKB(NEW.geometry, 'ndr') IS DISTINCT FROM ST_AsEWKB(OLD.geometry, 'ndr')
        OR ST_AsEWKB(NEW.centroid, 'ndr') IS DISTINCT FROM ST_AsEWKB(OLD.centroid, 'ndr')
    ) THEN
        NEW.merge_key := events_compute_merge_key(
            NEW.category,
            NEW.threat_subtype,
            NEW.impact,
            NEW.geometry_kind,
            NEW.region_katottg_code,
            NEW.oblast_code,
            NEW.vector_mode,
            NEW.geometry,
            NEW.centroid,
            NEW.details
        );
    END IF;
    RETURN NEW;
END
$$;
"""

EVENTS_SET_MERGE_KEY_TRIGGER = """
CREATE TRIGGER events_set_merge_key
BEFORE INSERT OR UPDATE ON events
FOR EACH ROW EXECUTE FUNCTION events_set_merge_key();
"""

# Fire once per statement whenever newly inserted rows need a merge check.
EVENTS_NOTIFY_INSERTED_FN = """
CREATE FUNCTION events_notify_inserted() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM new_rows WHERE merge_checked_at IS NULL) THEN
        PERFORM pg_notify('events_inserted', '');
    END IF;
    RETURN NULL;
END
$$;
"""

EVENTS_NOTIFY_INSERTED_TRIGGER = """
CREATE TRIGGER events_notify_inserted
AFTER INSERT ON events
REFERENCING NEW TABLE AS new_rows
FOR EACH STATEMENT EXECUTE FUNCTION events_notify_inserted();
"""

# Leave out internal merge columns so updating merge_checked_at on a non-merged event
# doesn't fire extra events_changed notifications.
EVENTS_NOTIFY_CHANGED_TRIGGER_V3 = """
CREATE TRIGGER events_notify_changed
AFTER INSERT OR DELETE OR UPDATE OF
    category,
    threat_subtype,
    severity,
    trust,
    is_expired,
    impact,
    region_katottg_code,
    oblast_code,
    geometry_kind,
    vector_mode,
    geometry,
    centroid,
    details,
    started_at,
    last_seen_at,
    expires_at,
    ended_at
ON events
FOR EACH ROW EXECUTE FUNCTION events_notify_changed();
"""

EVENTS_NOTIFY_CHANGED_TRIGGER_V2 = """
CREATE TRIGGER events_notify_changed
AFTER INSERT OR UPDATE OR DELETE ON events
FOR EACH ROW EXECUTE FUNCTION events_notify_changed();
"""


def upgrade() -> None:
    op.add_column(
        "events",
        sa.Column("merge_key", sa.Text(), server_default="", nullable=False),
    )
    op.add_column(
        "events",
        sa.Column("merge_checked_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.execute(EVENTS_COMPUTE_MERGE_KEY_FN)
    op.execute(EVENTS_SET_MERGE_KEY_FN)
    op.execute(EVENTS_SET_MERGE_KEY_TRIGGER)

    # Backfill existing rows so new events can still merge with recent pre-migration ones,
    # without queueing old rows for a merge pass themselves.
    op.execute(
        """
        UPDATE events
        SET merge_key = events_compute_merge_key(
                category,
                threat_subtype,
                impact,
                geometry_kind,
                region_katottg_code,
                oblast_code,
                vector_mode,
                geometry,
                centroid,
                details
            ),
            merge_checked_at = COALESCE(updated_at, created_at, now())
        """
    )

    op.create_index(
        "ix_events_merge_pending",
        "events",
        ["merge_key", "id"],
        unique=False,
        postgresql_where=sa.text("merge_checked_at IS NULL"),
    )
    op.create_index(
        "ix_events_merge_key_last_seen",
        "events",
        ["merge_key", "last_seen_at"],
        unique=False,
    )

    op.execute(EVENTS_NOTIFY_INSERTED_FN)
    op.execute(EVENTS_NOTIFY_INSERTED_TRIGGER)
    op.execute("DROP TRIGGER IF EXISTS events_notify_changed ON events")
    op.execute(EVENTS_NOTIFY_CHANGED_TRIGGER_V3)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS events_notify_changed ON events")
    op.execute(EVENTS_NOTIFY_CHANGED_TRIGGER_V2)
    op.execute("DROP TRIGGER IF EXISTS events_notify_inserted ON events")
    op.execute("DROP FUNCTION IF EXISTS events_notify_inserted()")
    op.drop_index("ix_events_merge_key_last_seen", table_name="events")
    op.drop_index("ix_events_merge_pending", table_name="events")
    op.execute("DROP TRIGGER IF EXISTS events_set_merge_key ON events")
    op.execute("DROP FUNCTION IF EXISTS events_set_merge_key()")
    op.execute(
        "DROP FUNCTION IF EXISTS events_compute_merge_key("
        "text, text, boolean, text, text, text, text, geometry, geometry, jsonb)"
    )
    op.drop_column("events", "merge_checked_at")
    op.drop_column("events", "merge_key")
