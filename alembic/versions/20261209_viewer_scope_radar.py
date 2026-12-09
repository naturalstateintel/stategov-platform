"""Viewer role without Clerk custom roles, scoped watch-list viewers, the
quarantine nag ledger and the watch-list radar's dismissals.

Every change is additive: new tables, and two new columns with defaults on
bill_action_quarantine. No existing row is rewritten or dropped.

- org_member_roles: the app-level role of an organization member whose Clerk
  role is the built-in `org:member`. Clerk's custom roles (`org:viewer`) need
  a paid add-on, so a viewer is stored in Clerk as `org:member` with
  public_metadata.sg_role = "viewer" and here as role = 'viewer'.
- org_member_list_scope: whether a viewer sees only the watch lists granted
  to them. No row, or scoped = false, means every list, so every existing
  viewer keeps every list until an admin turns scoping on.
- watch_list_viewer_grants: the lists a scoped viewer may read.
- bill_action_quarantine.last_notified_at / notify_count: when the operator
  was last emailed about a held row (workers/blr_quarantine_nag.py), and how
  many times.
- watch_list_keyword_ignores: radar hits a workspace tracked or ignored for a
  watch list, so the same hit is not offered again.

Revision ID: 20261209_viewer_scope_radar
Revises: 20261208_review_reminder_sends
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261209_viewer_scope_radar"
down_revision = "20261208_review_reminder_sends"
branch_labels = None
depends_on = None


def _now() -> sa.Column:
    return sa.Column(
        "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.create_table(
        "org_member_roles",
        sa.Column("org_id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=True),
        _now(),
        sa.PrimaryKeyConstraint("org_id", "user_id", name="pk_org_member_roles"),
        sa.CheckConstraint(
            "role IN ('viewer', 'editor', 'admin')", name="ck_org_member_roles_role"
        ),
    )
    op.create_table(
        "org_member_list_scope",
        sa.Column("org_id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("scoped", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("updated_by", sa.Text(), nullable=True),
        _now(),
        sa.PrimaryKeyConstraint("org_id", "user_id", name="pk_org_member_list_scope"),
    )
    op.create_table(
        "watch_list_viewer_grants",
        sa.Column("org_id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("list_id", sa.Text(), nullable=False),
        sa.Column("granted_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint(
            "org_id", "user_id", "list_id", name="pk_watch_list_viewer_grants"
        ),
    )
    op.add_column(
        "bill_action_quarantine",
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bill_action_quarantine",
        sa.Column("notify_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.create_index(
        "ix_bill_action_quarantine_held",
        "bill_action_quarantine",
        ["first_seen_at"],
        postgresql_where=sa.text("status = 'quarantined'"),
    )
    op.create_table(
        "watch_list_keyword_ignores",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("list_id", sa.Text(), nullable=False),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False, server_default="ignored"),
        sa.Column("matched_term", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint(
            "tenant_key", "list_id", "source_type", "source_id",
            name="pk_watch_list_keyword_ignores",
        ),
        sa.CheckConstraint(
            "source_type IN ('bill', 'hearing', 'agenda', 'transcript', 'document')",
            name="ck_watch_list_keyword_ignores_source",
        ),
        sa.CheckConstraint(
            "action IN ('ignored', 'tracked')", name="ck_watch_list_keyword_ignores_action"
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_table("watch_list_keyword_ignores")
    op.drop_index("ix_bill_action_quarantine_held", table_name="bill_action_quarantine")
    op.drop_column("bill_action_quarantine", "notify_count")
    op.drop_column("bill_action_quarantine", "last_notified_at")
    op.drop_table("watch_list_viewer_grants")
    op.drop_table("org_member_list_scope")
    op.drop_table("org_member_roles")
