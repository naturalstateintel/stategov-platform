"""Reviewer reminders: a claim per reminder, and an organization opt-out.

workers/review_reminders.py sends two kinds of reminder for expert feedback
requests (org_feedback_requests and the personal sg1-feedback document):

- pre_due_24h: one polite note to a reviewer who has not answered, in the 24
  hours before their request is due.
- overdue_admin_digest: one summary to the organization's admins and the
  request's sender listing reviewers who are more than a day past due, at most
  once per 48 hour window.

Tables:

- review_reminder_sends: one row per reminder, claimed under dedupe_key before
  anything is sent, so a reminder goes out at most once. request_id is NULL
  for an admin summary, which covers many requests.
- org_review_reminder_prefs: one row per workspace that changed the default.
  No row means reminders are on.

Revision ids are capped at 32 characters by alembic_version.version_num.

Revision ID: 20261208_review_reminder_sends
Revises: 20261208_blr_action_quarantine
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261208_review_reminder_sends"
down_revision = "20261208_blr_action_quarantine"
branch_labels = None
depends_on = None

STATUSES = ("pending", "sent", "dry_run", "killed", "held", "suppressed", "failed", "skipped")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.create_table(
        "review_reminder_sends",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column(
            "request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("review_requests.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "recipient_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("review_recipients.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("recipient_email", sa.Text(), nullable=False),
        sa.Column("reminder_kind", sa.Text(), nullable=False),
        sa.Column("window_key", sa.Text(), nullable=False),
        sa.Column("dedupe_key", sa.Text(), nullable=False, unique=True),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("resend_id", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "reminder_kind IN ('pre_due_24h', 'overdue_admin_digest')",
            name="ck_review_reminder_sends_kind",
        ),
        sa.CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")",
            name="ck_review_reminder_sends_status",
        ),
        sa.UniqueConstraint(
            "reminder_kind",
            "request_id",
            "recipient_email",
            "window_key",
            name="uq_review_reminder_sends_kind_request_email_window",
        ),
    )
    op.create_index(
        "ix_review_reminder_sends_tenant", "review_reminder_sends", ["tenant_key", "created_at"]
    )
    op.create_table(
        "org_review_reminder_prefs",
        sa.Column("tenant_key", sa.Text(), primary_key=True),
        sa.Column(
            "review_reminders_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_table("org_review_reminder_prefs")
    op.drop_index("ix_review_reminder_sends_tenant", table_name="review_reminder_sends")
    op.drop_table("review_reminder_sends")
