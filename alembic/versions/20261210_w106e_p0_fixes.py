"""Hidden bills by reference, debounced watch-list notices, three-tier team
roles, Done marking up, per-bill alert mutes and the video SLA ledger.

Every change is additive. No existing row is rewritten or dropped, and the
downgrade keeps every row an upgrade-era write made.

- bill_ref_is_hidden(text): true while an active `hide_bill` overlay covers
  the bill a workspace reference names ("2027R:SB1" or "bill:2027R:SB1").
  Workspaces key bills by reference, not id, so the reader surfaces that hold
  references (notes, bill records, hot bills, watch lists) filter with this.
- org_list_add_notices: a watch-list "new bill" email waits here for five
  minutes, and goes out only if the bill is still on the list then, so an add
  undone within five minutes emails nobody. `origin` keeps whether a person
  added the bill or the app suggested it; only a person's add is ever mailed.
- org_member_roles.role: also 'team_leader' and 'outside_reviewer'. The check
  constraint is replaced by a wider one; 'viewer' stays valid and reads as
  team leader.
- org_review_bills.markup_completed_at / markup_completed_by /
  markup_amendment_count: a team leader's "Done marking up". A new amendment
  filed after it reopens the bill (read time, nothing rewritten).
- org_bill_alert_mutes: one person's one-tap mute of one bill's alerts in one
  workspace.
- video_sla_alerts: hearings that ended with a transcript but no video past
  the SLA, and when the operator was told (workers/video_sla_watch.py).

Revision ID: 20261210_w106e_p0_fixes
Revises: 20261209_viewer_scope_radar
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261210_w106e_p0_fixes"
down_revision = "20261209_viewer_scope_radar"
branch_labels = None
depends_on = None

_OLD_ROLES = "role IN ('viewer', 'editor', 'admin')"
_NEW_ROLES = "role IN ('viewer', 'editor', 'admin', 'team_leader', 'outside_reviewer')"


def _ts(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=None if nullable else sa.func.now(),
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute(
        """
        CREATE FUNCTION bill_ref_is_hidden(ref text) RETURNS boolean LANGUAGE sql STABLE AS $$
            SELECT EXISTS (
                SELECT 1
                FROM editorial_overlays o
                JOIN bills b ON b.id = o.target_id
                JOIN sessions s ON s.id = b.session_id
                WHERE o.target_type = 'bill' AND o.overlay_kind = 'hide_bill'
                  AND o.status = 'active' AND (o.expires_at IS NULL OR o.expires_at > now())
                  AND upper(s.code || ':' || b.bill_id)
                      = upper(regexp_replace(btrim(coalesce(ref, '')), '^bill:', '', 'i'))
            )
        $$
        """
    )

    op.create_table(
        "org_list_add_notices",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("list_id", sa.Text(), nullable=False),
        sa.Column("bill_key", sa.Text(), nullable=False),
        sa.Column("requested_by", sa.Text(), nullable=False),
        sa.Column("origin", sa.Text(), nullable=False, server_default="manual"),
        sa.Column("payload", sa.dialects.postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("result", sa.dialects.postgresql.JSONB(), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint(
            "origin IN ('manual', 'suggestion', 'ai', 'system', 'import')",
            name="ck_org_list_add_notices_origin",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'cancelled', 'skipped', 'failed')",
            name="ck_org_list_add_notices_status",
        ),
    )
    op.create_index(
        "uq_org_list_add_notices_pending",
        "org_list_add_notices",
        ["tenant_key", "list_id", "bill_key"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_org_list_add_notices_due",
        "org_list_add_notices",
        ["due_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )

    op.drop_constraint("ck_org_member_roles_role", "org_member_roles", type_="check")
    op.execute(
        f"ALTER TABLE org_member_roles ADD CONSTRAINT ck_org_member_roles_role "
        f"CHECK ({_NEW_ROLES}) NOT VALID"
    )
    op.execute("ALTER TABLE org_member_roles VALIDATE CONSTRAINT ck_org_member_roles_role")

    op.add_column("org_review_bills", _ts("markup_completed_at", nullable=True))
    op.add_column("org_review_bills", sa.Column("markup_completed_by", sa.Text(), nullable=True))
    op.add_column(
        "org_review_bills", sa.Column("markup_amendment_count", sa.Integer(), nullable=True)
    )

    op.create_table(
        "org_bill_alert_mutes",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("bill_key", sa.Text(), nullable=False),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("tenant_key", "user_id", "bill_key", name="pk_org_bill_alert_mutes"),
    )

    op.create_table(
        "video_sla_alerts",
        sa.Column("hearing_id", sa.Text(), primary_key=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("hearing_date", sa.Date(), nullable=True),
        sa.Column("ingest_status", sa.Text(), nullable=True),
        _ts("first_seen_at"),
        _ts("last_notified_at", nullable=True),
        sa.Column("notify_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        _ts("resolved_at", nullable=True),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_table("video_sla_alerts")
    op.drop_table("org_bill_alert_mutes")
    op.drop_column("org_review_bills", "markup_amendment_count")
    op.drop_column("org_review_bills", "markup_completed_by")
    op.drop_column("org_review_bills", "markup_completed_at")
    # Lossless: rows written with a new role stay. The old constraint comes back
    # NOT VALID, so it binds new writes without rejecting rows already there.
    op.drop_constraint("ck_org_member_roles_role", "org_member_roles", type_="check")
    op.execute(
        f"ALTER TABLE org_member_roles ADD CONSTRAINT ck_org_member_roles_role "
        f"CHECK ({_OLD_ROLES}) NOT VALID"
    )
    op.drop_index("ix_org_list_add_notices_due", table_name="org_list_add_notices")
    op.drop_index("uq_org_list_add_notices_pending", table_name="org_list_add_notices")
    op.drop_table("org_list_add_notices")
    op.execute("DROP FUNCTION bill_ref_is_hidden(text)")
