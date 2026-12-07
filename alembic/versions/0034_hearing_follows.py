"""Follow hearings + document-change alerts.

Three pieces:
- `meeting_document_snapshots` — per-poll captures of a meeting's document
  list (the agenda_snapshots pattern) so emit_document_change_events can
  diff added/removed documents.
- `tenant_watch_subscriptions.scheduled_meeting_id` + item_type 'hearing' —
  follow ONE meeting (agenda + document changes for just that hearing).
- alert_events event types `document_added` / `document_removed`.

Revision ID: 0034_hearing_follows
Revises: 0033_meeting_documents
Create Date: 2026-07-06
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0034_hearing_follows"
down_revision = "0033_meeting_documents"
branch_labels = None
depends_on = None

_EVENT_TYPES_OLD = (
    "'status_changed', 'hearing_scheduled', 'vote_recorded', "
    "'refile_detected', 'agenda_posted', 'action_added', "
    "'amendment_filed', 'amendment_status_changed', 'sponsor_changed', "
    "'version_added', 'committee_referred', 'agenda_changed', "
    "'agenda_amendment', 'topic_match'"
)
_EVENT_TYPES_NEW = _EVENT_TYPES_OLD + ", 'document_added', 'document_removed'"


def upgrade() -> None:
    op.create_table(
        "meeting_document_snapshots",
        sa.Column(
            "id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "meeting_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "captured_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "documents", sa.dialects.postgresql.JSONB, nullable=False
        ),
    )
    op.create_index(
        "ix_meeting_document_snapshots_meeting_id",
        "meeting_document_snapshots",
        ["meeting_id"],
    )

    op.add_column(
        "tenant_watch_subscriptions",
        sa.Column(
            "scheduled_meeting_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_tenant_watch_subscriptions_scheduled_meeting_id",
        "tenant_watch_subscriptions",
        ["scheduled_meeting_id"],
    )
    op.drop_constraint(
        "ck_tws_item_type", "tenant_watch_subscriptions", type_="check"
    )
    op.create_check_constraint(
        "ck_tws_item_type",
        "tenant_watch_subscriptions",
        "item_type IN ('bill', 'committee', 'topic', 'hearing')",
    )
    op.drop_constraint(
        "ck_tws_ref_matches_type", "tenant_watch_subscriptions", type_="check"
    )
    op.create_check_constraint(
        "ck_tws_ref_matches_type",
        "tenant_watch_subscriptions",
        "(item_type = 'bill' AND bill_id IS NOT NULL)"
        " OR (item_type = 'committee' AND committee_id IS NOT NULL)"
        " OR (item_type = 'topic' AND topic_terms IS NOT NULL)"
        " OR (item_type = 'hearing' AND scheduled_meeting_id IS NOT NULL)",
    )

    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({_EVENT_TYPES_NEW})",
    )


def downgrade() -> None:
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({_EVENT_TYPES_OLD})",
    )
    op.drop_constraint(
        "ck_tws_ref_matches_type", "tenant_watch_subscriptions", type_="check"
    )
    op.create_check_constraint(
        "ck_tws_ref_matches_type",
        "tenant_watch_subscriptions",
        "(item_type = 'bill' AND bill_id IS NOT NULL)"
        " OR (item_type = 'committee' AND committee_id IS NOT NULL)"
        " OR (item_type = 'topic' AND topic_terms IS NOT NULL)",
    )
    op.drop_constraint(
        "ck_tws_item_type", "tenant_watch_subscriptions", type_="check"
    )
    op.create_check_constraint(
        "ck_tws_item_type",
        "tenant_watch_subscriptions",
        "item_type IN ('bill', 'committee', 'topic')",
    )
    op.drop_index(
        "ix_tenant_watch_subscriptions_scheduled_meeting_id",
        table_name="tenant_watch_subscriptions",
    )
    op.drop_column("tenant_watch_subscriptions", "scheduled_meeting_id")
    op.drop_index(
        "ix_meeting_document_snapshots_meeting_id",
        table_name="meeting_document_snapshots",
    )
    op.drop_table("meeting_document_snapshots")
