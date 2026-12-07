"""Amendments keyed by chamber, and the important_action alert type.

1. ArkLeg numbers amendments per chamber: HB1007 (2025R) has House Amendments
   1 and 2 and Senate Amendment 1. `uq_amendments_natural` was
   (bill_id, amendment_number), so H1 and S1 collided and one of them was
   silently overwritten. The key becomes (bill_id, chamber, amendment_number).

   The amendment alert emitters now match on chamber too. The two dozen
   amendment events already in alert_events carry no chamber, so they are
   stamped here from the amendment row they were emitted for. Before this
   migration (bill, number) was unique, so that lookup is unambiguous. Without
   the stamp, the emitters would read those events as being about some other
   amendment and send them again.

2. `important_action`: one email-worthy bill action (a failed vote, an
   expunged vote, a re-referral, ...), emitted only when
   IMPORTANT_ACTION_ALERTS_ENABLED is on. The widened CHECK constraint is
   added NOT VALID: every existing row already satisfies the narrower list,
   and skipping the 2.5M-row scan keeps the exclusive lock on alert_events
   short. New rows are still checked.

   It joins the "a bill actually moves" preference group. Accounts and
   subscribers get it at the cadence they already chose for status_changed,
   so nobody who asked for bill-movement emails is left out, and nobody who
   turned them off is opted back in.

Revision ID: 20261028b_amend_chamber_alerts
Revises: 20261028_docket_jobs
Create Date: 2026-10-28
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261028b_amend_chamber_alerts"
down_revision = "20261028_docket_jobs"
branch_labels = None
depends_on = None


# Keep these lists in sync with models.AlertEvent.ck_alert_events_type.
_TYPES_WITHOUT = (
    "'status_changed', 'hearing_scheduled', 'vote_recorded', 'refile_detected', "
    "'agenda_posted', 'action_added', 'amendment_filed', "
    "'amendment_status_changed', 'sponsor_changed', 'version_added', "
    "'committee_referred', 'agenda_changed', 'agenda_amendment', 'topic_match', "
    "'document_added', 'document_removed', 'document_revised', "
    "'agenda_published', 'agenda_revised', 'recommended_for_study'"
)
_TYPES_WITH = _TYPES_WITHOUT + ", 'important_action'"

# Frozen copy of the subscribable types as of this revision, for the
# users.email_event_cadences server default. Same reasoning as 0044: a
# migration must mean the same thing whenever it runs. A test asserts the code
# constant still matches.
_SUBSCRIBABLE_EVENT_TYPES = (
    "agenda_amendment",
    "agenda_changed",
    "agenda_published",
    "agenda_revised",
    "amendment_filed",
    "document_added",
    "document_removed",
    "document_revised",
    "hearing_scheduled",
    "important_action",
    "recommended_for_study",
    "status_changed",
    "topic_match",
    "vote_recorded",
)


def _default_map_sql(types: tuple[str, ...]) -> str:
    return (
        "'{" + ", ".join(f'"{t}": "immediate"' for t in types) + "}'::jsonb"
    )


STAMP_AMENDMENT_EVENT_CHAMBER_SQL = """
    UPDATE alert_events e
    SET payload = e.payload || jsonb_build_object('chamber', a.chamber)
    FROM amendments a
    WHERE e.event_type IN ('amendment_filed', 'amendment_status_changed',
                           'agenda_amendment')
      AND NOT jsonb_exists(e.payload, 'chamber')
      AND a.bill_id = e.bill_id
      AND a.amendment_number = e.payload->>'amendment_number'
"""

# Give important_action the cadence the row already has for status_changed.
# A map without status_changed (that type turned off) stays without it.
BACKFILL_USER_CADENCES_SQL = """
    UPDATE users
    SET email_event_cadences = email_event_cadences
        || jsonb_build_object('important_action',
                              email_event_cadences->'status_changed')
    WHERE jsonb_exists(email_event_cadences, 'status_changed')
      AND NOT jsonb_exists(email_event_cadences, 'important_action')
"""
BACKFILL_SUBSCRIBER_CADENCES_SQL = """
    UPDATE email_subscribers
    SET event_cadences = event_cadences
        || jsonb_build_object('important_action',
                              event_cadences->'status_changed')
    WHERE jsonb_exists(event_cadences, 'status_changed')
      AND NOT jsonb_exists(event_cadences, 'important_action')
"""


def upgrade() -> None:
    # Fail fast instead of queueing behind a long ingester transaction (and
    # making every other query queue behind us).
    op.execute("SET LOCAL lock_timeout = '15s'")

    op.execute(STAMP_AMENDMENT_EVENT_CHAMBER_SQL)

    op.drop_constraint("uq_amendments_natural", "amendments", type_="unique")
    op.execute(
        "ALTER TABLE amendments ADD CONSTRAINT uq_amendments_natural "
        "UNIQUE NULLS NOT DISTINCT (bill_id, chamber, amendment_number)"
    )

    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.execute(
        "ALTER TABLE alert_events ADD CONSTRAINT ck_alert_events_type "
        f"CHECK (event_type IN ({_TYPES_WITH})) NOT VALID"
    )

    op.alter_column(
        "users",
        "email_event_cadences",
        server_default=sa.text(_default_map_sql(_SUBSCRIBABLE_EVENT_TYPES)),
    )
    op.execute(BACKFILL_USER_CADENCES_SQL)
    op.execute(BACKFILL_SUBSCRIBER_CADENCES_SQL)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute(
        "UPDATE users SET email_event_cadences = email_event_cadences - 'important_action'"
    )
    op.execute(
        "UPDATE email_subscribers SET event_cadences = event_cadences - 'important_action'"
    )
    op.alter_column(
        "users",
        "email_event_cadences",
        server_default=sa.text(
            _default_map_sql(
                tuple(t for t in _SUBSCRIBABLE_EVENT_TYPES if t != "important_action")
            )
        ),
    )
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.execute("DELETE FROM alert_events WHERE event_type = 'important_action'")
    op.execute(
        "ALTER TABLE alert_events ADD CONSTRAINT ck_alert_events_type "
        f"CHECK (event_type IN ({_TYPES_WITHOUT}))"
    )
    # Going back to one row per (bill, number) has to drop one side of every
    # H/S pair. Keep the earliest-filed row, as the old upsert would have.
    op.execute(
        """
        DELETE FROM amendments a
        USING amendments b
        WHERE a.bill_id = b.bill_id
          AND a.amendment_number = b.amendment_number
          AND (a.filed_date, a.id) > (b.filed_date, b.id)
        """
    )
    op.drop_constraint("uq_amendments_natural", "amendments", type_="unique")
    op.create_unique_constraint(
        "uq_amendments_natural", "amendments", ["bill_id", "amendment_number"]
    )
