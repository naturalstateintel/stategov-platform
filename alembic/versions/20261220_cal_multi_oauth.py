"""Allow a reader to connect multiple OAuth calendars simultaneously (e.g.,
work Outlook + personal Google, or multiple accounts).

Upgrades:
- `user_calendar_oauth`: adds surrogate UUID primary key `id` so one user can
  hold multiple connections (unique per `(user_id, provider, lower(account_email))`
  so reconnecting the same account updates in place while adding a second
  provider or email creates a new connection).
- `user_calendar_push_events`: keys synced events by `(connection_id, meeting_id)`
  so every connected calendar independently tracks its own remote event IDs and
  content hashes.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261220_cal_multi_oauth"
down_revision = "20261219_cal_oauth_can_read"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. user_calendar_oauth: user_id PK -> surrogate UUID id PK
    op.add_column(
        "user_calendar_oauth",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
    )
    op.execute(sa.text("ALTER TABLE user_calendar_oauth DROP CONSTRAINT user_calendar_oauth_pkey"))
    op.create_primary_key("user_calendar_oauth_pkey", "user_calendar_oauth", ["id"])
    op.create_index("ix_user_calendar_oauth_user_id", "user_calendar_oauth", ["user_id"])
    op.execute(
        sa.text(
            "CREATE UNIQUE INDEX uq_user_calendar_oauth_user_prov_email "
            "ON user_calendar_oauth (user_id, provider, lower(account_email)) "
            "WHERE account_email IS NOT NULL"
        )
    )

    # 2. user_calendar_push_events: key by (connection_id, meeting_id)
    op.add_column(
        "user_calendar_push_events",
        sa.Column(
            "connection_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("user_calendar_oauth.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.execute(
        sa.text(
            "UPDATE user_calendar_push_events e "
            "SET connection_id = o.id "
            "FROM user_calendar_oauth o "
            "WHERE o.user_id = e.user_id AND o.provider = e.provider"
        )
    )
    op.execute(sa.text("DELETE FROM user_calendar_push_events WHERE connection_id IS NULL"))
    op.alter_column("user_calendar_push_events", "connection_id", nullable=False)
    op.execute(
        sa.text(
            "ALTER TABLE user_calendar_push_events DROP CONSTRAINT pk_user_calendar_push_events"
        )
    )
    op.create_primary_key(
        "pk_user_calendar_push_events",
        "user_calendar_push_events",
        ["connection_id", "meeting_id"],
    )
    op.create_index(
        "ix_user_calendar_push_events_conn_cal",
        "user_calendar_push_events",
        ["connection_id", "calendar_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_user_calendar_push_events_conn_cal", table_name="user_calendar_push_events")
    op.execute(
        sa.text(
            "ALTER TABLE user_calendar_push_events DROP CONSTRAINT pk_user_calendar_push_events"
        )
    )
    # Keep at most one row per (user_id, meeting_id) on downgrade.
    op.execute(
        sa.text(
            "DELETE FROM user_calendar_push_events a "
            "USING user_calendar_push_events b "
            "WHERE a.user_id = b.user_id AND a.meeting_id = b.meeting_id AND a.ctid < b.ctid"
        )
    )
    op.drop_column("user_calendar_push_events", "connection_id")
    op.create_primary_key(
        "pk_user_calendar_push_events",
        "user_calendar_push_events",
        ["user_id", "meeting_id"],
    )

    op.execute(sa.text("DROP INDEX IF EXISTS uq_user_calendar_oauth_user_prov_email"))
    op.drop_index("ix_user_calendar_oauth_user_id", table_name="user_calendar_oauth")
    op.execute(sa.text("ALTER TABLE user_calendar_oauth DROP CONSTRAINT user_calendar_oauth_pkey"))
    op.execute(
        sa.text(
            "DELETE FROM user_calendar_oauth a "
            "USING user_calendar_oauth b "
            "WHERE a.user_id = b.user_id AND a.connected_at < b.connected_at"
        )
    )
    op.drop_column("user_calendar_oauth", "id")
    op.create_primary_key("user_calendar_oauth_pkey", "user_calendar_oauth", ["user_id"])
