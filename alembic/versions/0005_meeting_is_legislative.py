"""scheduled_meetings.is_legislative — filter UI to committee/floor meetings

Revision ID: 0005_meeting_is_legislative
Revises: 0004_bill_status_text
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005_meeting_is_legislative"
down_revision: str | None = "0004_bill_status_text"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "scheduled_meetings",
        sa.Column(
            "is_legislative",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_index(
        "ix_scheduled_meetings_is_legislative",
        "scheduled_meetings",
        ["is_legislative"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_scheduled_meetings_is_legislative",
        table_name="scheduled_meetings",
    )
    op.drop_column("scheduled_meetings", "is_legislative")
