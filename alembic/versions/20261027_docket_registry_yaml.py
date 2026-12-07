"""docket registry yaml: shadow tables for the per-county registry files.

The registry moved from hand-coded Python into reviewed YAML files
(docket/registry/<county>.yaml). ingest.ensure_registry writes them into the
local_* tables at the start of every ingest run. This adds the fields those
files carry beyond today's columns, and one row per source a body uses.

Additive only: three new tables, nothing altered. The fields go in shadow
tables keyed by jurisdiction and body, not in local_jurisdictions and
local_bodies, because the API lists bodies in table order: adding values to
every body row would rewrite each row and reorder bodies of the same kind.
No API reads these tables yet (Square statewide WS2).

Revision ID: 20261027_docket_registry_yaml
Revises: 20261026_ws3_geo_spine
Create Date: 2026-10-27
"""

from __future__ import annotations

from alembic import op

revision = "20261027_docket_registry_yaml"
down_revision = "20261026_ws3_geo_spine"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE local_jurisdiction_registry (
            jurisdiction_id UUID PRIMARY KEY
                REFERENCES local_jurisdictions(id) ON DELETE CASCADE,
            registry_file VARCHAR(64) NOT NULL,
            kind VARCHAR(24) NOT NULL,
            county_fips VARCHAR(5),
            census_class VARCHAR(2),
            public_contact JSONB,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE local_body_registry (
            body_id UUID PRIMARY KEY REFERENCES local_bodies(id) ON DELETE CASCADE,
            registry_file VARCHAR(64) NOT NULL,
            tier VARCHAR(1),
            records_mode VARCHAR(16),
            coverage_state VARCHAR(24) NOT NULL,
            coverage_override JSONB,
            cadence JSONB,
            custodian JSONB,
            seat_key VARCHAR(64),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE local_body_sources (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            body_id UUID NOT NULL REFERENCES local_bodies(id) ON DELETE CASCADE,
            key VARCHAR(48) NOT NULL,
            roles JSONB NOT NULL DEFAULT '[]'::jsonb,
            platform VARCHAR(32),
            adapter VARCHAR(32),
            url TEXT NOT NULL,
            config JSONB NOT NULL DEFAULT '{}'::jsonb,
            collector VARCHAR(64),
            enabled BOOLEAN NOT NULL DEFAULT false,
            adapter_version VARCHAR(32),
            cadence_class VARCHAR(24),
            politeness_bucket VARCHAR(128),
            next_check_due TIMESTAMPTZ,
            registry_file VARCHAR(64) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_local_body_sources_body_key UNIQUE (body_id, key)
        )
        """
    )
    op.execute("CREATE INDEX ix_local_body_sources_body_id ON local_body_sources (body_id)")


def downgrade() -> None:
    op.execute("DROP TABLE local_body_sources")
    op.execute("DROP TABLE local_body_registry")
    op.execute("DROP TABLE local_jurisdiction_registry")
