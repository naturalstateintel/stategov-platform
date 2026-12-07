"""bill_actions.arkleg_rcs — capture RCS numbers from FTP feed

ChamberActions.txt has the RCS number in column 8 alongside each
action row. The FTP ingester previously discarded it; the vote
ingester needs it as the primary discovery surface for which roll
calls to fetch from `/Bills/Votes`.

Schema-only — no backfill. The next FTP poll repopulates.

Revision ID: 0012_bill_actions_rcs
Revises: 0011_roll_call_votes
Create Date: 2026-05-08

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0012_bill_actions_rcs"
down_revision: str | None = "0011_roll_call_votes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "bill_actions",
        sa.Column("arkleg_rcs", sa.String(32), nullable=True),
    )
    op.create_index(
        "ix_bill_actions_arkleg_rcs",
        "bill_actions",
        ["arkleg_rcs"],
        postgresql_where=sa.text("arkleg_rcs IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_bill_actions_arkleg_rcs", table_name="bill_actions")
    op.drop_column("bill_actions", "arkleg_rcs")
