"""Alert settings per follow group (a Floor watch list).

One row per (owner, group). No row means today's behavior: every update.
mode 'stages' keeps only the named stages; 'off' sends nothing for the group.
campuses narrows bill alerts to bills whose title or subtitle names one of
them as whole words, minus any excluded name. Read by the notifier at send
time; nothing here is a legislative fact.

Spec: specs/campus-reports-and-list-alerts.md (UA System and ASU System demo,
2026-11-06).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261106_list_alert_settings"
down_revision = "20261105_version_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tenant_watch_group_alerts",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("watchlist_id", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False, server_default="all"),
        sa.Column("stages", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"),
        sa.Column("campuses", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"),
        sa.Column("excluded", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.PrimaryKeyConstraint("tenant_key", "watchlist_id"),
        sa.CheckConstraint("mode IN ('all', 'stages', 'off')", name="ck_twga_mode"),
    )


def downgrade() -> None:
    op.drop_table("tenant_watch_group_alerts")
