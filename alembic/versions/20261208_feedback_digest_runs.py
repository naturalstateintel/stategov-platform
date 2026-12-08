"""Feedback digest runs: one row per twice-daily digest slot.

The org mail worker emails a digest of in-app feedback (GitHub issues labeled
from-app) at 08:00 and 16:30 America/Chicago. Each slot is claimed here under
its slot_key before anything is fetched or sent, so a slot is never mailed
twice and a failed slot can be retried (workers/feedback_digest.py).

Revision ID: 20261208_feedback_digest_runs
Revises: 20261207_report_snap_org_shares
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261208_feedback_digest_runs"
down_revision = "20261207_report_snap_org_shares"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.create_table(
        "feedback_digest_runs",
        sa.Column("slot_key", sa.Text(), primary_key=True),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("recipient", sa.Text(), nullable=False),
        sa.Column("resend_id", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'skipped_empty', 'failed')",
            name="feedback_digest_runs_status_check",
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_table("feedback_digest_runs")
