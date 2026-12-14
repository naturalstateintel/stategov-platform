"""Live push calendar sync (StateGov -> Google Calendar & Microsoft Outlook)
and org-watchlist scoping for calendar feeds.

Adds:
- user_calendar_links.feed_org_id / feed_scope: lets a private ICS subscription
  include the reader's active organization watchlists (respecting member list
  scope and viewer grants) or all hearings.
- user_calendar_oauth push-sync columns: tracks write capability, push toggle,
  dedicated secondary "StateGov" calendar ID, org binding, scope, and last
  sync status/count.
- calendar_oauth_tickets push intent columns: remembers whether the reader
  started sign-in to enable live push sync and which org/scope was active.
- user_calendar_push_events: maps (user_id, meeting_id) to the remote event ID
  and a SHA-256 content hash so unchanged meetings stay quiet (zero API writes)
  while time, room, cancellation, agenda, or exhibit changes patch in place.

Additive only.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261216_cal_push_sync"
down_revision = "20261216_w108_router_windows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_calendar_links", sa.Column("feed_org_id", sa.String(128), nullable=True))
    op.add_column(
        "user_calendar_links",
        sa.Column("feed_scope", sa.String(16), nullable=False, server_default="tracked"),
    )
    op.create_check_constraint(
        "ck_user_calendar_links_feed_scope",
        "user_calendar_links",
        "feed_scope IN ('tracked', 'all')",
    )

    op.add_column(
        "user_calendar_oauth",
        sa.Column("can_write", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "user_calendar_oauth",
        sa.Column("push_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("user_calendar_oauth", sa.Column("push_calendar_id", sa.Text(), nullable=True))
    op.add_column(
        "user_calendar_oauth", sa.Column("push_org_id", sa.String(128), nullable=True)
    )
    op.add_column(
        "user_calendar_oauth",
        sa.Column("push_scope", sa.String(16), nullable=False, server_default="tracked"),
    )
    op.add_column(
        "user_calendar_oauth",
        sa.Column("last_pushed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "user_calendar_oauth", sa.Column("last_push_error", sa.String(64), nullable=True)
    )
    op.add_column(
        "user_calendar_oauth", sa.Column("last_push_count", sa.Integer(), nullable=True)
    )
    op.create_check_constraint(
        "ck_user_calendar_oauth_push_scope",
        "user_calendar_oauth",
        "push_scope IN ('tracked', 'all')",
    )

    op.add_column(
        "calendar_oauth_tickets",
        sa.Column("want_push", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "calendar_oauth_tickets",
        sa.Column("push_scope", sa.String(16), nullable=False, server_default="tracked"),
    )
    op.add_column(
        "calendar_oauth_tickets", sa.Column("org_id", sa.String(128), nullable=True)
    )

    op.create_table(
        "user_calendar_push_events",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("meeting_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("calendar_id", sa.Text(), nullable=False),
        sa.Column("external_event_id", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column(
            "synced_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("user_id", "meeting_id", name="pk_user_calendar_push_events"),
        sa.CheckConstraint(
            "provider IN ('outlook', 'google')",
            name="ck_user_calendar_push_events_provider",
        ),
    )
    op.create_index(
        "ix_user_calendar_push_events_user_cal",
        "user_calendar_push_events",
        ["user_id", "calendar_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_user_calendar_push_events_user_cal", table_name="user_calendar_push_events"
    )
    op.drop_table("user_calendar_push_events")

    op.drop_column("calendar_oauth_tickets", "org_id")
    op.drop_column("calendar_oauth_tickets", "push_scope")
    op.drop_column("calendar_oauth_tickets", "want_push")

    op.drop_constraint(
        "ck_user_calendar_oauth_push_scope", "user_calendar_oauth", type_="check"
    )
    op.drop_column("user_calendar_oauth", "last_push_count")
    op.drop_column("user_calendar_oauth", "last_push_error")
    op.drop_column("user_calendar_oauth", "last_pushed_at")
    op.drop_column("user_calendar_oauth", "push_scope")
    op.drop_column("user_calendar_oauth", "push_org_id")
    op.drop_column("user_calendar_oauth", "push_calendar_id")
    op.drop_column("user_calendar_oauth", "push_enabled")
    op.drop_column("user_calendar_oauth", "can_write")

    op.drop_constraint(
        "ck_user_calendar_links_feed_scope", "user_calendar_links", type_="check"
    )
    op.drop_column("user_calendar_links", "feed_scope")
    op.drop_column("user_calendar_links", "feed_org_id")
