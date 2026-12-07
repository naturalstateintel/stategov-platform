"""scheduled_meetings.agenda_text — full extracted agenda PDF text.

Stores the text pulled from each agenda PDF (already extracted for the
bill-measure regex; previously discarded). Agendas with no bill numbers
— interim/ALC study meetings, rules review — now have something real to
surface instead of "agenda not posted yet", and watchlists can match on
agenda content (topics/agencies/legislators), not just regex-pulled
bills.

Nullable, no server default: existing rows are populated by a one-time
backfill (scripts/backfill_agenda_text.py); the ingester fills new rows
on its extraction path.

Revision ID: 0032_agenda_text
Revises: 0031_bill_watchers_view
Create Date: 2026-06-15
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0032_agenda_text"
down_revision = "0031_bill_watchers_view"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "scheduled_meetings",
        sa.Column("agenda_text", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("scheduled_meetings", "agenda_text")
