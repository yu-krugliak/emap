"""gazetteer table (КАТОТТГ + OSM + PostGIS geometries)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.create_table(
        "gazetteer",
        sa.Column("id", sa.Integer(), sa.Identity(), nullable=False),
        sa.Column("katottg_code", sa.Text(), nullable=True),
        sa.Column("katottg_category", sa.Text(), nullable=True),
        sa.Column("osm_type", sa.Text(), nullable=True),
        sa.Column("osm_id", sa.BigInteger(), nullable=True),
        sa.Column("level", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("name_norm", sa.Text(), nullable=False),
        sa.Column(
            "alt_names",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column(
            "alt_names_norm",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column("parent_id", sa.Integer(), nullable=True),
        sa.Column("oblast_code", sa.Text(), nullable=True),
        sa.Column(
            "parent_names_norm",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column("population", sa.Integer(), nullable=True),
        sa.Column(
            "centroid",
            geoalchemy2.Geometry(geometry_type="POINT", srid=4326, spatial_index=False),
            nullable=False,
        ),
        sa.Column(
            "geometry",
            geoalchemy2.Geometry(geometry_type="GEOMETRY", srid=4326, spatial_index=False),
            nullable=False,
        ),
        sa.Column("source", sa.Text(), server_default="katottg+osm", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "level IN ('oblast', 'raion', 'hromada', 'settlement', 'city_district', "
            "'street', 'landmark', 'road', 'water', 'foreign')",
            name=op.f("ck_gazetteer_level"),
        ),
        sa.ForeignKeyConstraint(
            ["parent_id"],
            ["gazetteer.id"],
            name=op.f("fk_gazetteer_parent_id_gazetteer"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_gazetteer")),
        sa.UniqueConstraint("katottg_code", name=op.f("uq_gazetteer_katottg_code")),
    )

    op.create_index("ix_gazetteer_name_norm", "gazetteer", ["name_norm"], unique=False)
    op.create_index(
        "ix_gazetteer_level_name_norm", "gazetteer", ["level", "name_norm"], unique=False
    )
    op.create_index("ix_gazetteer_oblast_code", "gazetteer", ["oblast_code"], unique=False)
    op.create_index("ix_gazetteer_parent_id", "gazetteer", ["parent_id"], unique=False)
    op.create_index("ix_gazetteer_osm", "gazetteer", ["osm_type", "osm_id"], unique=False)
    op.create_index(
        "ix_gazetteer_alt_names_norm_gin",
        "gazetteer",
        ["alt_names_norm"],
        unique=False,
        postgresql_using="gin",
    )
    op.create_index(
        "ix_gazetteer_name_norm_trgm",
        "gazetteer",
        ["name_norm"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"name_norm": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_gazetteer_centroid_gist",
        "gazetteer",
        ["centroid"],
        unique=False,
        postgresql_using="gist",
    )
    op.create_index(
        "ix_gazetteer_geometry_gist",
        "gazetteer",
        ["geometry"],
        unique=False,
        postgresql_using="gist",
    )


def downgrade() -> None:
    op.drop_index("ix_gazetteer_geometry_gist", table_name="gazetteer")
    op.drop_index("ix_gazetteer_centroid_gist", table_name="gazetteer")
    op.drop_index("ix_gazetteer_name_norm_trgm", table_name="gazetteer")
    op.drop_index("ix_gazetteer_alt_names_norm_gin", table_name="gazetteer")
    op.drop_index("ix_gazetteer_osm", table_name="gazetteer")
    op.drop_index("ix_gazetteer_parent_id", table_name="gazetteer")
    op.drop_index("ix_gazetteer_oblast_code", table_name="gazetteer")
    op.drop_index("ix_gazetteer_level_name_norm", table_name="gazetteer")
    op.drop_index("ix_gazetteer_name_norm", table_name="gazetteer")
    op.drop_table("gazetteer")
