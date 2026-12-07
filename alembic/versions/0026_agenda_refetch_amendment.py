"""Agenda re-fetch content hash + agenda_amendment alert event type.

Two schema changes supporting tighter agenda change-detection:

1. scheduled_meetings.agenda_pdf_content_hash — sha256 of the last-fetched
   agenda PDF bytes. Lets the ingester detect an in-place PDF edit under the
   SAME url (the url-string diff in Stage-1 never fires for those) and skip
   redundant re-extraction when the bytes are unchanged.

2. alert_events 'agenda_amendment' event type — fires when an amendment lands
   on a bill that's on an upcoming committee agenda ("amendment to a hearing").
   Requires widening the ck_alert_events_type CHECK constraint.

Revision ID: 0026_agenda_refetch_amendment
Revises: 0025_jurisdiction_decouple
Create Date: 2026-06-08
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0026_agenda_refetch_amendment"
down_revision = "0025_jurisdiction_decouple"
branch_labels = None
depends_on = None


# Keep these lists in sync with models.AlertEvent.ck_alert_events_type.
_TYPES_WITHOUT = (
    "'status_changed', 'hearing_scheduled', 'vote_recorded', 'refile_detected', "
    "'agenda_posted', 'action_added', 'amendment_filed', "
    "'amendment_status_changed', 'sponsor_changed', 'version_added', "
    "'committee_referred', 'agenda_changed'"
)
_TYPES_WITH = _TYPES_WITHOUT + ", 'agenda_amendment'"


def upgrade() -> None:
    op.add_column(
        "scheduled_meetings",
        sa.Column("agenda_pdf_content_hash", sa.String(64), nullable=True),
    )
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({_TYPES_WITH})",
    )


def downgrade() -> None:
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    # Purge rows of the type being removed so re-adding the narrower constraint
    # doesn't fail on them — the type no longer exists after downgrade.
    op.execute("DELETE FROM alert_events WHERE event_type = 'agenda_amendment'")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({_TYPES_WITHOUT})",
    )
    op.drop_column("scheduled_meetings", "agenda_pdf_content_hash")
