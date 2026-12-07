"""money_watch_cache + money_legislator_filers: the core's one cached copy of
Arkansas Watch campaign-finance data (specs/legacy-feature-port.md section 5).

Both tables are derived and safe to rebuild: Arkansas Watch is the system of
record and the refresher (money/refresh.py) repopulates them. Additive only.

Revision ID: 0054_money_watch_cache
Revises: 0053_legislator_social
Create Date: 2026-10-26
"""

from __future__ import annotations

from alembic import op

revision = "0054_money_watch_cache"
down_revision = "0053_legislator_social"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS money_watch_cache (
            path TEXT PRIMARY KEY,
            status INTEGER NOT NULL,
            payload JSONB NOT NULL,
            fetched_at TIMESTAMPTZ NOT NULL,
            requested_at TIMESTAMPTZ NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_money_watch_cache_fetched_at "
        "ON money_watch_cache (fetched_at)"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS money_legislator_filers (
            legislator_id UUID PRIMARY KEY
                REFERENCES legislators(id) ON DELETE CASCADE,
            filer_id INTEGER,
            filer_name TEXT,
            confidence VARCHAR(8),
            alternates INTEGER NOT NULL DEFAULT 0,
            matched_at TIMESTAMPTZ NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_money_legislator_filers_filer_id "
        "ON money_legislator_filers (filer_id)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS money_legislator_filers")
    op.execute("DROP TABLE IF EXISTS money_watch_cache")
