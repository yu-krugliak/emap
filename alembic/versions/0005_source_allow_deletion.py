"""add sources.allow_deletion and notify on events DELETE

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENTS_NOTIFY_FN_V2 = """
CREATE OR REPLACE FUNCTION events_notify_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    rec RECORD;
BEGIN
    rec := CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    PERFORM pg_notify(
        'events_changed',
        json_build_object(
            'op', TG_OP,
            'event_id', rec.id,
            'trust', rec.trust,
            'is_expired', rec.is_expired
        )::text
    );
    RETURN NULL;
END
$$;
"""

EVENTS_TRIGGER_V2 = """
CREATE TRIGGER events_notify_changed
AFTER INSERT OR UPDATE OR DELETE ON events
FOR EACH ROW EXECUTE FUNCTION events_notify_changed();
"""

EVENTS_NOTIFY_FN_V1 = """
CREATE OR REPLACE FUNCTION events_notify_changed() RETURNS trigger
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

EVENTS_TRIGGER_V1 = """
CREATE TRIGGER events_notify_changed
AFTER INSERT OR UPDATE ON events
FOR EACH ROW EXECUTE FUNCTION events_notify_changed();
"""


def upgrade() -> None:
    op.add_column(
        "sources",
        sa.Column("allow_deletion", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.execute(EVENTS_NOTIFY_FN_V2)
    op.execute("DROP TRIGGER IF EXISTS events_notify_changed ON events")
    op.execute(EVENTS_TRIGGER_V2)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS events_notify_changed ON events")
    op.execute(EVENTS_NOTIFY_FN_V1)
    op.execute(EVENTS_TRIGGER_V1)
    op.drop_column("sources", "allow_deletion")
