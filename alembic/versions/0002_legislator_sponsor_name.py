"""legislators.sponsor_name — join key from BillSponsors.txt

Revision ID: 0002_legislator_sponsor_name
Revises: 0001_initial
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_legislator_sponsor_name"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "legislators",
        sa.Column("sponsor_name", sa.String(128), nullable=True),
    )
    op.create_index(
        "ix_legislators_sponsor_name", "legislators", ["sponsor_name"]
    )


def downgrade() -> None:
    op.drop_index("ix_legislators_sponsor_name", table_name="legislators")
    op.drop_column("legislators", "sponsor_name")
