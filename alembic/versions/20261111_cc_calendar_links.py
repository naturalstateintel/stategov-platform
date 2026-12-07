"""The reader's calendar: who they are, and their two calendar links.

users.legislator_id: "I am Rep./Sen. ___", chosen in preferences. Nullable,
SET NULL on legislator delete.

user_calendar_links: one row per account. feed_token_hash is the SHA-256 of
the token in their private subscribe feed URL (the token itself is never
stored). external_url is the private ICS address of their own Outlook or
Google calendar, overlaid in the app.

Additive only: one nullable column and one new table.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261111_cc_calendar_links"
down_revision = "20261111_cc_sync_watch_groups"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "legislator_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("legislators.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_users_legislator_id", "users", ["legislator_id"])
    op.create_table(
        "user_calendar_links",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("feed_token_hash", sa.String(64), nullable=True),
        sa.Column("feed_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("external_url", sa.Text(), nullable=True),
        sa.Column("external_saved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.UniqueConstraint("feed_token_hash", name="uq_user_calendar_links_feed_token_hash"),
    )


def downgrade() -> None:
    op.drop_table("user_calendar_links")
    op.drop_index("ix_users_legislator_id", table_name="users")
    op.drop_column("users", "legislator_id")
