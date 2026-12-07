"""meeting_changes: audit log for scheduled_meetings fields the FTP ingest
overwrites (reconciliation policy: show the diff, don't silently overwrite).

Additive only: one new append-only table. Nothing existing is touched.

Revision ID: 20261027b_meeting_changes
Revises: 20261027b_docket_member_photos
Create Date: 2026-10-27
"""
from __future__ import annotations

from alembic import op

revision = "20261027b_meeting_changes"
down_revision = "20261027b_docket_member_photos"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE scheduled_meeting_changes (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            meeting_id UUID REFERENCES scheduled_meetings(id) ON DELETE SET NULL,
            arkleg_meeting_id VARCHAR(32) NOT NULL,
            field VARCHAR(32) NOT NULL,
            old_value TEXT,
            new_value TEXT,
            source VARCHAR(32) NOT NULL,
            changed_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_scheduled_meeting_changes_meeting "
        "ON scheduled_meeting_changes (meeting_id, changed_at)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS scheduled_meeting_changes")
