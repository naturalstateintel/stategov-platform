"""scheduled_meetings.arkleg_meeting_id — natural key for upsert

The first ingester pass loaded scheduled_meetings without a unique
constraint, so 19.5k rows landed with no dedup key. Wipe those, add
the column, enforce uniqueness — the next ingester poll repopulates
cleanly within minutes.

Revision ID: 0003_meeting_arkleg_id
Revises: 0002_legislator_sponsor_name
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_meeting_arkleg_id"
down_revision: str | None = "0002_legislator_sponsor_name"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Wipe the no-key dump from the first poll — ingester will repopulate.
    op.execute("DELETE FROM scheduled_meetings")
    op.add_column(
        "scheduled_meetings",
        sa.Column("arkleg_meeting_id", sa.String(32), nullable=False),
    )
    op.create_unique_constraint(
        "uq_scheduled_meetings_arkleg_meeting_id",
        "scheduled_meetings",
        ["arkleg_meeting_id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_scheduled_meetings_arkleg_meeting_id",
        "scheduled_meetings",
        type_="unique",
    )
    op.drop_column("scheduled_meetings", "arkleg_meeting_id")
