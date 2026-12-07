"""Interim intelligence feed — three new alert_events types.

The interim/study side of the substrate: bill-LESS committee agendas (ALC
study meetings, rule reviews) and the "recommended for study in the interim"
disposition never fired anything today because every existing agenda emitter
requires a committee_agendas row carrying a bill_id. Three new event types
carry the interim signal, all gated behind a widened ck_alert_events_type:

- `agenda_published`  — a future committee meeting first exposes an agenda PDF
  (bill-less or not) to a tenant watching that committee or a matching topic.
- `agenda_revised`    — the same meeting's agenda PDF content hash changed.
- `recommended_for_study` — a watched bill's status text says it was
  recommended for study in the interim (flattened to disposition elsewhere).

Widen the CHECK constraint (drop + re-create — copy the 0026 pattern). No new
columns: the agenda emitters read scheduled_meetings.agenda_text / _content_hash
/ _fetched_at (all already present) and the study emitter reads bills.status.

Revision ID: 0035_interim_events
Revises: 0034_hearing_follows
Create Date: 2026-07-06
"""
from __future__ import annotations

from alembic import op


revision = "0035_interim_events"
down_revision = "0034_hearing_follows"
branch_labels = None
depends_on = None


# Keep these lists in sync with models.AlertEvent.ck_alert_events_type.
_TYPES_WITHOUT = (
    "'status_changed', 'hearing_scheduled', 'vote_recorded', 'refile_detected', "
    "'agenda_posted', 'action_added', 'amendment_filed', "
    "'amendment_status_changed', 'sponsor_changed', 'version_added', "
    "'committee_referred', 'agenda_changed', 'agenda_amendment', 'topic_match', "
    "'document_added', 'document_removed'"
)
_TYPES_WITH = (
    _TYPES_WITHOUT + ", 'agenda_published', 'agenda_revised', 'recommended_for_study'"
)


def upgrade() -> None:
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({_TYPES_WITH})",
    )


def downgrade() -> None:
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    # Purge rows of the types being removed so re-adding the narrower constraint
    # doesn't fail on them — the types no longer exist after downgrade.
    op.execute(
        "DELETE FROM alert_events WHERE event_type IN "
        "('agenda_published', 'agenda_revised', 'recommended_for_study')"
    )
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({_TYPES_WITHOUT})",
    )
