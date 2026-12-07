"""Self-serve onboarding emails: enrollments and a durable send outbox.

Free, Pro and Enterprise self-serve buyers get a short email sequence
(onboarding/self_serve.py). An enrollment is one person's sequence; each
email in it is one outbox row that the worker sends when it falls due.

Additive only: the organization onboarding tables (onboarding_orgs,
onboarding_sends, onboarding_opt_outs) are untouched.

Revision ID: 20261207_self_serve_onboarding
Revises: 20261203_amendment_texts
Create Date: 2026-12-07
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261207_self_serve_onboarding"
down_revision = "20261203_amendment_texts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.create_table(
        "self_serve_onboarding_enrollments",
        sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("clerk_user_id", sa.Text(), nullable=False),
        sa.Column("sequence", sa.Text(), nullable=False),
        sa.Column("source_event_id", sa.Text(), nullable=False),
        sa.Column("org_id", sa.Text(), nullable=True),
        sa.Column("recipient_email", sa.Text(), nullable=False),
        sa.Column("workspace_invite_url", sa.Text(), nullable=True),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "sequence IN ('free', 'pro', 'enterprise')", name="ck_ss_onboarding_enroll_sequence"
        ),
        sa.UniqueConstraint("source_event_id", name="uq_ss_onboarding_enroll_source"),
    )
    op.create_index(
        "uq_ss_onboarding_enroll_user_seq_org",
        "self_serve_onboarding_enrollments",
        ["clerk_user_id", "sequence", sa.text("coalesce(org_id, '')")],
        unique=True,
    )
    op.create_index(
        "ix_ss_onboarding_enroll_org",
        "self_serve_onboarding_enrollments",
        ["org_id"],
        postgresql_where=sa.text("org_id IS NOT NULL"),
    )

    op.create_table(
        "self_serve_onboarding_sends",
        sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "enrollment_id",
            sa.UUID(),
            sa.ForeignKey("self_serve_onboarding_enrollments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("clerk_user_id", sa.Text(), nullable=False),
        sa.Column("email_key", sa.Text(), nullable=False),
        sa.Column("recipient_email", sa.Text(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("provider_message_id", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("skip_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'skipped', 'cancelled', 'failed')",
            name="ck_ss_onboarding_sends_status",
        ),
        sa.CheckConstraint(
            "email_key IN ('free_0', 'free_1', 'free_2', 'pro_0', 'pro_1', 'pro_2', "
            "'enterprise_0')",
            name="ck_ss_onboarding_sends_email_key",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_ss_onboarding_sends_idem"),
    )
    op.create_index(
        "ix_ss_onboarding_sends_status_due",
        "self_serve_onboarding_sends",
        ["status", "due_at"],
    )
    op.create_index(
        "uq_ss_onboarding_sends_enroll_key",
        "self_serve_onboarding_sends",
        ["enrollment_id", "email_key"],
        unique=True,
    )
    op.create_index(
        "ix_ss_onboarding_sends_user",
        "self_serve_onboarding_sends",
        ["clerk_user_id"],
    )


def downgrade() -> None:
    op.drop_table("self_serve_onboarding_sends")
    op.drop_table("self_serve_onboarding_enrollments")
