"""scheduled_meetings.is_cancelled — derived from Special Meeting Time

ArkLeg encodes "Meeting Cancelled" in the Special Meeting Time field
(col 9 of ScheduledMeetings.txt), not a dedicated column. Surface it
as a boolean so the UI doesn't have to keyword-match.

Revision ID: 0007_meeting_is_cancelled
Revises: 0006_bill_disposition
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0007_meeting_is_cancelled"
down_revision: str | None = "0006_bill_disposition"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "scheduled_meetings",
        sa.Column(
            "is_cancelled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_index(
        "ix_scheduled_meetings_is_cancelled",
        "scheduled_meetings",
        ["is_cancelled"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_scheduled_meetings_is_cancelled",
        table_name="scheduled_meetings",
    )
    op.drop_column("scheduled_meetings", "is_cancelled")
