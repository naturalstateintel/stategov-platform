"""docket health: job heartbeats and each body's last successful check.

``local_heartbeats`` holds one row per docket job (the ingester run, each
collector step, the alerts run), upserted when the job finishes, so
``GET /api/docket/health`` can say when each last succeeded and when it is due
again. ``local_bodies.last_success_at`` is the last check of the body's sources
that finished (ok or partial); the ledger's dark rule reads it
(``docs/docket-health.md``). Additive only: one new table, one nullable column.

Revision ID: 20261026_docket_health
Revises: 0057_committee_member_history
Create Date: 2026-10-26
"""

from __future__ import annotations

from alembic import op

revision = "20261026_docket_health"
down_revision = "0057_committee_member_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE local_heartbeats (
            job VARCHAR(64) PRIMARY KEY,
            last_started_at TIMESTAMPTZ,
            last_finished_at TIMESTAMPTZ,
            last_success_at TIMESTAMPTZ,
            last_status VARCHAR(16),
            last_note TEXT,
            last_stats JSONB NOT NULL DEFAULT '{}'::jsonb,
            next_due_at TIMESTAMPTZ,
            runs_ok INTEGER NOT NULL DEFAULT 0,
            runs_failed INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("ALTER TABLE local_bodies ADD COLUMN last_success_at TIMESTAMPTZ")


def downgrade() -> None:
    op.execute("ALTER TABLE local_bodies DROP COLUMN last_success_at")
    op.execute("DROP TABLE local_heartbeats")
