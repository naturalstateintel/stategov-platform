"""tracked_bills + bill_alert_subscriptions + bill_alert_events

Phase 1.5 cross-device tracking + alerts. Three tables:
- tracked_bills: which bills a user is watching
- bill_alert_subscriptions: per-bill, per-channel notification opt-in
- bill_alert_events: append-only outbox the notifier worker drains

Revision ID: 0008_tracked_bills_alerts
Revises: 0007_meeting_is_cancelled
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0008_tracked_bills_alerts"
down_revision: str | None = "0007_meeting_is_cancelled"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tracked_bills",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("user_id", "bill_id"),
    )
    op.create_index(
        "ix_tracked_bills_bill_id", "tracked_bills", ["bill_id"]
    )

    op.create_table(
        "bill_alert_subscriptions",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("user_id", "bill_id", "channel"),
        sa.CheckConstraint(
            "channel IN ('email', 'sms', 'push')",
            name="ck_bill_alert_subscriptions_channel",
        ),
    )
    op.create_index(
        "ix_bill_alert_subscriptions_bill_id",
        "bill_alert_subscriptions",
        ["bill_id"],
    )

    op.create_table(
        "bill_alert_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "dispatched_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.CheckConstraint(
            "event_type IN ('status_changed', 'hearing_scheduled', "
            "'vote_recorded', 'refile_detected')",
            name="ck_bill_alert_events_type",
        ),
    )
    op.create_index(
        "ix_bill_alert_events_user_id",
        "bill_alert_events",
        ["user_id"],
    )
    op.create_index(
        "ix_bill_alert_events_bill_id",
        "bill_alert_events",
        ["bill_id"],
    )
    # Partial index — the notifier worker only ever scans undispatched rows.
    op.create_index(
        "ix_bill_alert_events_undispatched",
        "bill_alert_events",
        ["created_at"],
        postgresql_where=sa.text("dispatched_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_bill_alert_events_undispatched", table_name="bill_alert_events"
    )
    op.drop_index("ix_bill_alert_events_bill_id", table_name="bill_alert_events")
    op.drop_index("ix_bill_alert_events_user_id", table_name="bill_alert_events")
    op.drop_table("bill_alert_events")

    op.drop_index(
        "ix_bill_alert_subscriptions_bill_id",
        table_name="bill_alert_subscriptions",
    )
    op.drop_table("bill_alert_subscriptions")

    op.drop_index("ix_tracked_bills_bill_id", table_name="tracked_bills")
    op.drop_table("tracked_bills")
