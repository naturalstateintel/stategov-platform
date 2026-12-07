"""docket key balances: the ingester's last read of each OpenRouter key.

The docket-ingester holds The Square's OpenRouter key and writes one row per
key role after every run: dollars left, whether that is low, when it was read
and how old the row may get before it is stale. ``GET /api/docket/health``
reads the row, so the web service needs no key (``docs/docket-health.md``
section 7). Additive only: one new table.

Revision ID: 20261027c_docket_key_balances
Revises: 20261027b_meeting_changes
Create Date: 2026-10-27
"""

from __future__ import annotations

from alembic import op

revision = "20261027c_docket_key_balances"
down_revision = "20261027b_meeting_changes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE local_key_balances (
            role VARCHAR(32) PRIMARY KEY,
            env VARCHAR(64),
            limit_usd DOUBLE PRECISION,
            usage_usd DOUBLE PRECISION,
            usage_weekly_usd DOUBLE PRECISION,
            remaining_usd DOUBLE PRECISION,
            limit_reset VARCHAR(32),
            low BOOLEAN,
            error TEXT,
            checked_at TIMESTAMPTZ NOT NULL,
            stale_after_seconds INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE local_key_balances")
