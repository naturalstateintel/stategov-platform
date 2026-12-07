"""bills.disposition — coarse procedural state for graveyard / refile UX

Revision ID: 0006_bill_disposition
Revises: 0005_meeting_is_legislative
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006_bill_disposition"
down_revision: str | None = "0005_meeting_is_legislative"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "bills",
        sa.Column(
            "disposition",
            sa.String(32),
            nullable=False,
            server_default="pending",
        ),
    )
    op.create_index("ix_bills_disposition", "bills", ["disposition"])


def downgrade() -> None:
    op.drop_index("ix_bills_disposition", table_name="bills")
    op.drop_column("bills", "disposition")
