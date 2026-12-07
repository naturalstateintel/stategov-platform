"""bills.status → TEXT (was VARCHAR(64), too short for action descriptions)

Revision ID: 0004_bill_status_text
Revises: 0003_meeting_arkleg_id
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004_bill_status_text"
down_revision: str | None = "0003_meeting_arkleg_id"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "bills",
        "status",
        existing_type=sa.String(64),
        type_=sa.Text(),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "bills",
        "status",
        existing_type=sa.Text(),
        type_=sa.String(64),
        existing_nullable=True,
    )
