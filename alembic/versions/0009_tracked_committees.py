"""tracked_committees

Per-user committee subscriptions, parallel to tracked_bills. The
stakeholder panel was unanimous: tracking unit is the committee (every
time it meets), not an individual meeting. Bills + committees are the
two trackable subjects.

Revision ID: 0009_tracked_committees
Revises: 0008_tracked_bills_alerts
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0009_tracked_committees"
down_revision: str | None = "0008_tracked_bills_alerts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tracked_committees",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "committee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("committees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("user_id", "committee_id"),
    )
    op.create_index(
        "ix_tracked_committees_committee_id",
        "tracked_committees",
        ["committee_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_tracked_committees_committee_id", table_name="tracked_committees"
    )
    op.drop_table("tracked_committees")
