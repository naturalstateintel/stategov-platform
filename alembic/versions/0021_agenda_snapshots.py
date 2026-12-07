"""agenda_snapshots table — historical captures of meeting agendas for diff.

Each row is one capture of an agenda's bill list at a point in time. The
agenda_changed emitter diffs the two most recent captures per meeting and
emits one alert_event per bill in the symmetric difference per watcher.

Revision ID: 0021_agenda_snapshots
Revises: 0020_bill_current_committee
Create Date: 2026-05-24
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0021_agenda_snapshots"
down_revision = "0020_bill_current_committee"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agenda_snapshots",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "meeting_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "captured_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "bill_ids",
            postgresql.JSONB,
            nullable=False,
        ),
        sa.Column(
            "source",
            sa.String(32),
            nullable=False,
            server_default=sa.text("'html_calendar'"),
        ),
    )
    op.create_index(
        "ix_agenda_snapshots_meeting_captured",
        "agenda_snapshots",
        ["meeting_id", "captured_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_agenda_snapshots_meeting_captured", table_name="agenda_snapshots")
    op.drop_table("agenda_snapshots")
