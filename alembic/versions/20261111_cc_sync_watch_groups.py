"""A follow group's own fields, and when a person last read their alerts.

`tenant_watch_groups` keeps what a named group carries beyond its follows:
the goals a reader wrote for a watch list, the suggested bills they marked
not relevant, the words they told the goal reader to skip, and the app's own
copy of the group (`app_state`, returned verbatim so a list keeps refs the
substrate cannot resolve). A group with a row here exists even with no
follows in it, so a new, empty watch list reaches every device.

No row means today's behavior: a group is only its follows. Nothing here is a
legislative fact and the notifier never reads it.

`users.alerts_seen_at` is when the person last read their alert inbox, so an
alert read on one device is read on all of them. Null means never.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261111_cc_sync_watch_groups"
down_revision = "20261106_list_alert_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tenant_watch_groups",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("watchlist_id", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("goals", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("dismissed", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("muted_terms", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("app_state", postgresql.JSONB(), nullable=True),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.PrimaryKeyConstraint("tenant_key", "watchlist_id"),
        sa.CheckConstraint("jsonb_typeof(goals) = 'array'", name="ck_twg_goals_array"),
        sa.CheckConstraint("jsonb_typeof(dismissed) = 'array'", name="ck_twg_dismissed_array"),
        sa.CheckConstraint("jsonb_typeof(muted_terms) = 'array'", name="ck_twg_muted_array"),
    )
    op.add_column("users", sa.Column("alerts_seen_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "alerts_seen_at")
    op.drop_table("tenant_watch_groups")
