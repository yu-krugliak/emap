"""Add sources.backfill_verified_at to track when the backfiller last confirmed the cursor.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-28

Updated alongside ``backfill_cursor``, including when a pass finds nothing new. Left out of
the ``sources_changed`` trigger columns so it doesn't cause source reloads.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "sources", sa.Column("backfill_verified_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("sources", "backfill_verified_at")
