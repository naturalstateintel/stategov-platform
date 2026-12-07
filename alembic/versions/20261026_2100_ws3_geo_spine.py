"""geo spine: shadow tables for every Arkansas zip and its governments.

Square statewide plan section 2.1 (WS3). Additive only: five new tables, no
foreign key to or from an existing table, nothing existing altered. The rows
are written by ``legtrack_platform.docket.geo_spine.load_spine`` (the docket
ingest run calls it), and nothing reads them unless DOCKET_GEO_SPINE=1.

Revision ID: 20261026_ws3_geo_spine
Revises: 20261026_ws9_records
Create Date: 2026-10-26
"""

from __future__ import annotations

from alembic import op

revision = "20261026_ws3_geo_spine"
down_revision = "20261026_ws9_records"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE geo_spine_versions (
            version VARCHAR(32) PRIMARY KEY,
            rule JSONB NOT NULL,
            sources JSONB NOT NULL,
            overrides JSONB NOT NULL,
            checks JSONB NOT NULL,
            build JSONB NOT NULL,
            counts JSONB NOT NULL,
            with_boundaries BOOLEAN NOT NULL,
            loaded_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE geo_zip (
            zip VARCHAR(5) PRIMARY KEY,
            zcta VARCHAR(5),
            kind VARCHAR(16) NOT NULL,
            mailing_name VARCHAR(80),
            zcta_join VARCHAR(16),
            pop2020 INTEGER,
            housing2020 INTEGER,
            ar_area_share DOUBLE PRECISION,
            lat DOUBLE PRECISION,
            lon DOUBLE PRECISION,
            primary_county_fips VARCHAR(5),
            incorporated_share DOUBLE PRECISION,
            spine_version VARCHAR(32) NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE geo_government (
            id UUID PRIMARY KEY,
            key VARCHAR(48) NOT NULL UNIQUE,
            kind VARCHAR(24) NOT NULL,
            name VARCHAR(160) NOT NULL,
            short_name VARCHAR(80) NOT NULL,
            geoid VARCHAR(16),
            county_fips VARCHAR(5),
            place_fips VARCHAR(7),
            lea_id VARCHAR(8),
            nces_id VARCHAR(8),
            census_class VARCHAR(16),
            city_class VARCHAR(16),
            active BOOLEAN,
            valid_from DATE,
            name_source VARCHAR(32) NOT NULL,
            boundary_source VARCHAR(32) NOT NULL,
            notes TEXT,
            pop2020 INTEGER,
            spine_version VARCHAR(32) NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX ix_geo_government_geoid ON geo_government (geoid)")
    op.execute(
        """
        CREATE TABLE geo_boundary (
            key VARCHAR(48) PRIMARY KEY,
            government_id UUID,
            layer VARCHAR(24) NOT NULL,
            source VARCHAR(32) NOT NULL,
            bbox JSONB NOT NULL,
            geometry JSONB NOT NULL,
            spine_version VARCHAR(32) NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX ix_geo_boundary_government_id ON geo_boundary (government_id)")
    op.execute(
        """
        CREATE TABLE geo_zip_government (
            zip VARCHAR(5) NOT NULL,
            government_id UUID NOT NULL,
            government_key VARCHAR(48) NOT NULL,
            layer VARCHAR(24) NOT NULL,
            residents INTEGER NOT NULL,
            pop_share DOUBLE PRECISION,
            area_share DOUBLE PRECISION,
            share DOUBLE PRECISION NOT NULL,
            small_part BOOLEAN NOT NULL,
            method VARCHAR(32) NOT NULL,
            spine_version VARCHAR(32) NOT NULL,
            PRIMARY KEY (zip, government_id)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_geo_zip_government_government_id ON geo_zip_government (government_id)"
    )


def downgrade() -> None:
    for t in (
        "geo_zip_government",
        "geo_boundary",
        "geo_government",
        "geo_zip",
        "geo_spine_versions",
    ):
        op.execute(f"DROP TABLE IF EXISTS {t}")
