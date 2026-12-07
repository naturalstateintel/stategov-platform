"""docket_polite: host state for the polite fetch layer, a geocode cache, and
a dirty flag on agenda items for the summary step.

Additive only: two new tables and two new columns with defaults. Every
existing item starts dirty, so the first summary run after this checks every
item once, as runs do today, and later runs read only changed items plus a
rotating sample.

Revision ID: 20261027a_docket_polite
Revises: 20261027_docket_registry_yaml
Create Date: 2026-10-27
"""
from __future__ import annotations

from alembic import op

revision = "20261027a_docket_polite"
down_revision = "20261027_docket_registry_yaml"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE local_crawl_hosts (
            host VARCHAR(255) PRIMARY KEY,
            robots_txt TEXT,
            robots_status INTEGER,
            robots_fetched_at TIMESTAMPTZ,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            breaker_level INTEGER NOT NULL DEFAULT 0,
            breaker_until TIMESTAMPTZ,
            last_failure_class VARCHAR(32),
            last_failure_at TIMESTAMPTZ,
            last_success_at TIMESTAMPTZ,
            blocked_since TIMESTAMPTZ,
            needs_human BOOLEAN NOT NULL DEFAULT false,
            paused BOOLEAN NOT NULL DEFAULT false,
            day DATE,
            day_count INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE local_geocode_cache (
            key VARCHAR(64) PRIMARY KEY,
            matched BOOLEAN NOT NULL,
            lat DOUBLE PRECISION,
            lng DOUBLE PRECISION,
            zip VARCHAR(10),
            fetched_at TIMESTAMPTZ NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL
        )
        """
    )
    op.execute(
        "ALTER TABLE local_agenda_items"
        " ADD COLUMN plain_dirty BOOLEAN NOT NULL DEFAULT true,"
        " ADD COLUMN plain_checked_at TIMESTAMPTZ"
    )
    op.execute(
        "CREATE INDEX ix_local_agenda_items_plain_dirty ON local_agenda_items (meeting_id)"
        " WHERE plain_dirty"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_local_agenda_items_plain_dirty")
    op.execute(
        "ALTER TABLE local_agenda_items DROP COLUMN IF EXISTS plain_checked_at,"
        " DROP COLUMN IF EXISTS plain_dirty"
    )
    op.execute("DROP TABLE IF EXISTS local_geocode_cache")
    op.execute("DROP TABLE IF EXISTS local_crawl_hosts")
