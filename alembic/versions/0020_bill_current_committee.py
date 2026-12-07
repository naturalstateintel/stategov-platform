"""bill_current_committee — add current_committee_id to bills

Adds a nullable FK column `current_committee_id` on `bills` pointing to
`committees.id`. The ingester sets this to the committee the bill is
currently referred to; NULL means not referred / not yet tracked.

This column is the signal source for the `committee_referred` alert emitter:
when `current_committee_id` changes vs the most recently emitted
`committee_referred` event for a (user, bill) pair, a new event fires.

Revision ID: 0020_bill_current_committee
Revises: 0019_bill_versions
Create Date: 2026-05-24
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020_bill_current_committee"
down_revision: str | None = "0019_bill_versions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "bills",
        sa.Column(
            "current_committee_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("committees.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_bills_current_committee_id",
        "bills",
        ["current_committee_id"],
        postgresql_where=sa.text("current_committee_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_bills_current_committee_id", table_name="bills")
    op.drop_column("bills", "current_committee_id")
