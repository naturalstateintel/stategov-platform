"""Archive agendas + document revision events.

- `scheduled_meetings.agenda_pdf_object_key` — the agenda PDF bytes now
  archive to object storage like documents and bill versions do (text was
  already stored; the source file was not).
- alert_events gains `document_revised` — a document re-posted under the
  SAME url (sha256 changed) now fires an event to the meeting's followers
  instead of being silently overwritten (reconciliation policy: show the
  diff). Document object keys become content-addressed so every revision's
  bytes stay in the bucket.

Revision ID: 0037_document_archive
Revises: 0036_bill_embeddings
Create Date: 2026-07-06
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0037_document_archive"
down_revision = "0036_bill_embeddings"
branch_labels = None
depends_on = None

_TYPES_OLD = (
    "'status_changed', 'hearing_scheduled', 'vote_recorded', "
    "'refile_detected', 'agenda_posted', 'action_added', "
    "'amendment_filed', 'amendment_status_changed', 'sponsor_changed', "
    "'version_added', 'committee_referred', 'agenda_changed', "
    "'agenda_amendment', 'topic_match', 'document_added', "
    "'document_removed', 'agenda_published', 'agenda_revised', "
    "'recommended_for_study'"
)
_TYPES_NEW = _TYPES_OLD + ", 'document_revised'"


def upgrade() -> None:
    op.add_column(
        "scheduled_meetings",
        sa.Column("agenda_pdf_object_key", sa.Text(), nullable=True),
    )
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({_TYPES_NEW})",
    )


def downgrade() -> None:
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({_TYPES_OLD})",
    )
    op.drop_column("scheduled_meetings", "agenda_pdf_object_key")
