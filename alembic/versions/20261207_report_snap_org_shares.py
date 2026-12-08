"""Public report snapshots and teammate bill shares.

- `report_public_snapshots`: a frozen copy of one rendered report (the bills
  that moved and the ones that did not) that a recipient opens with no login
  through report.html?t=<token>. Only the token's SHA-256 is stored. Each
  snapshot expires (90 days by default) and can be revoked.
- `org_shares`: one row per recipient each time a member shares a bill (or
  another record) with a teammate, with what the mail send returned.

Revision ID: 20261207_report_snap_org_shares
Revises: 20261207_user_email_daily_brief
Create Date: 2026-12-07
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261207_report_snap_org_shares"
down_revision = "20261207_user_email_daily_brief"
branch_labels = None
depends_on = None


def _now() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


def upgrade() -> None:
    op.create_table(
        "report_public_snapshots",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("token_hash", sa.Text(), nullable=False, unique=True),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("report_id", sa.Text(), nullable=False),
        sa.Column("org_name", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False, server_default=sa.text("'weekly'")),
        sa.Column("week_label", sa.Text(), nullable=True),
        sa.Column("statement", sa.Text(), nullable=True),
        sa.Column("payload_json", postgresql.JSONB(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=True),
        _now(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_report_public_snapshots_report",
        "report_public_snapshots",
        ["tenant_key", "report_id", sa.text("created_at DESC")],
    )
    op.create_table(
        "org_shares",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("sender_user_id", sa.Text(), nullable=False),
        sa.Column("sender_name", sa.Text(), nullable=True),
        sa.Column("recipient_email", sa.Text(), nullable=False),
        sa.Column("recipient_name", sa.Text(), nullable=True),
        sa.Column("recipient_user_id", sa.Text(), nullable=True),
        sa.Column("ref", sa.Text(), nullable=False),
        sa.Column("bill_title", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("mail_status", sa.Text(), nullable=True),
        _now(),
    )
    op.create_index(
        "ix_org_shares_ref", "org_shares", ["tenant_key", "ref", sa.text("created_at DESC")]
    )
    op.create_index(
        "ix_org_shares_tenant", "org_shares", ["tenant_key", sa.text("created_at DESC")]
    )


def downgrade() -> None:
    op.drop_index("ix_org_shares_tenant", table_name="org_shares")
    op.drop_index("ix_org_shares_ref", table_name="org_shares")
    op.drop_table("org_shares")
    op.drop_index("ix_report_public_snapshots_report", table_name="report_public_snapshots")
    op.drop_table("report_public_snapshots")
