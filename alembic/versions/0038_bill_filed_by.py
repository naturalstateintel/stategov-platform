"""Persist the committee filer on bills.

Committee-filed bills ("By: House Management", Joint Budget appropriations)
have no individual sponsors in LegislativeMembers.txt, so the ingester's
sponsor pass dropped their filer string entirely (skipped_no_legislator) and
they surfaced with a blank sponsor list. `bills.filed_by` keeps that string
verbatim; the next ingester poll fills it for every session still in the
FTP files — no separate backfill.

Revision ID: 0038_bill_filed_by
Revises: 0037_document_archive
Create Date: 2026-07-06
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0038_bill_filed_by"
down_revision = "0037_document_archive"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bills",
        sa.Column("filed_by", sa.String(length=256), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bills", "filed_by")
