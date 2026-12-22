"""baseline: sources, raw_messages, NOTIFY triggers

Revision ID: 0001
Revises:
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# Shared function for both raw_messages triggers. Postgres only allows transition tables
# on single-event triggers without a column list, so we split it into two triggers instead
# of one "AFTER INSERT OR UPDATE OF status". The payload is intentionally empty: workers
# claim rows with SKIP LOCKED so they don't need IDs, and firing once per statement keeps
# a 1,000-row backfill from spamming 1,000 notifications. All-duplicate ON CONFLICT DO
# NOTHING batches won't fire at all.
RAW_MESSAGES_NOTIFY_FN = """
CREATE FUNCTION raw_messages_notify_new() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF EXISTS (SELECT 1 FROM new_rows WHERE status = 'new') THEN
            PERFORM pg_notify('raw_messages_new', '');
        END IF;
    ELSIF TG_OP = 'UPDATE' THEN
        IF EXISTS (
            SELECT 1
            FROM new_rows n
            JOIN old_rows o ON o.id = n.id
            WHERE n.status = 'new' AND o.status IS DISTINCT FROM 'new'
        ) THEN
            PERFORM pg_notify('raw_messages_new', '');
        END IF;
    END IF;
    RETURN NULL;
END
$$;
"""

RAW_MESSAGES_TRIGGERS = [
    """
    CREATE TRIGGER raw_messages_notify_insert
    AFTER INSERT ON raw_messages
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION raw_messages_notify_new();
    """,
    """
    CREATE TRIGGER raw_messages_notify_update
    AFTER UPDATE ON raw_messages
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION raw_messages_notify_new();
    """,
]

# Skip backfill_cursor and updated_at here on purpose: the cursor updates on every write
# batch and shouldn't force the listener to reload its source list.
SOURCES_NOTIFY_FN = """
CREATE FUNCTION sources_notify_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('sources_changed', '');
    RETURN NULL;
END
$$;
"""

SOURCES_TRIGGER = """
CREATE TRIGGER sources_notify_changed
AFTER INSERT OR DELETE OR UPDATE OF
    name, tg_username, tg_peer_id, is_official, trust, default_region_code, is_active
ON sources
FOR EACH STATEMENT EXECUTE FUNCTION sources_notify_changed();
"""


def upgrade() -> None:
    op.create_table(
        "sources",
        sa.Column("id", sa.SmallInteger(), sa.Identity(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), server_default="telegram", nullable=False),
        sa.Column("tg_username", sa.Text(), nullable=True),
        sa.Column("tg_peer_id", sa.BigInteger(), nullable=True),
        sa.Column("is_official", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("trust", sa.Numeric(3, 2), nullable=False),
        sa.Column("default_region_code", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("backfill_cursor", sa.BigInteger(), nullable=True),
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
        sa.CheckConstraint("trust >= 0 AND trust <= 1", name=op.f("ck_sources_trust_range")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sources")),
        sa.UniqueConstraint("tg_peer_id", name=op.f("uq_sources_tg_peer_id")),
    )

    op.create_table(
        "raw_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("source_id", sa.SmallInteger(), nullable=False),
        sa.Column("external_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("text_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reply_to_external_id", sa.BigInteger(), nullable=True),
        sa.Column("fwd_from_peer_id", sa.BigInteger(), nullable=True),
        sa.Column("fwd_from_msg_id", sa.BigInteger(), nullable=True),
        sa.Column("grouped_id", sa.BigInteger(), nullable=True),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="new", nullable=False),
        sa.Column("attempts", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "origin IN ('live', 'backfill', 'replay')", name=op.f("ck_raw_messages_origin")
        ),
        sa.CheckConstraint(
            "status IN ('new', 'processing', 'done', 'failed', 'skipped')",
            name=op.f("ck_raw_messages_status"),
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name=op.f("fk_raw_messages_source_id_sources"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_raw_messages")),
        sa.UniqueConstraint(
            "source_id", "external_id", name=op.f("uq_raw_messages_source_id_external_id")
        ),
    )
    op.create_index(
        "ix_raw_messages_status_new",
        "raw_messages",
        ["id"],
        unique=False,
        postgresql_where=sa.text("status = 'new'"),
    )

    op.execute(RAW_MESSAGES_NOTIFY_FN)
    for ddl in RAW_MESSAGES_TRIGGERS:
        op.execute(ddl)
    op.execute(SOURCES_NOTIFY_FN)
    op.execute(SOURCES_TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS sources_notify_changed ON sources")
    op.execute("DROP FUNCTION IF EXISTS sources_notify_changed()")
    op.execute("DROP TRIGGER IF EXISTS raw_messages_notify_update ON raw_messages")
    op.execute("DROP TRIGGER IF EXISTS raw_messages_notify_insert ON raw_messages")
    op.execute("DROP FUNCTION IF EXISTS raw_messages_notify_new()")
    op.drop_index("ix_raw_messages_status_new", table_name="raw_messages")
    op.drop_table("raw_messages")
    op.drop_table("sources")
