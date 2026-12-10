"""Two alert types: a bill added to a watch list, and every new bill filed.

Additive: no existing row is rewritten or removed on upgrade.

- `alert_events.event_type` also allows `watchlist_bill_added` (a teammate put
  a bill on an organization watch list) and `new_bill_filed` (a bill was
  filed; opt-in only).
- One `new_bill_filed` row per bill, as a partial unique index, so a poll that
  runs twice never emits the same filing twice.
- `alert_emit_watermarks`: the instant after which a bill counts as newly
  filed. Seeded with the moment this migration runs, so no bill already in the
  table is ever announced as new.
- New accounts start with `watchlist_bill_added` on the daily digest and
  `new_bill_filed` off (`users.email_event_cadences` default). Accounts that
  exist are left as they are: a missing key reads as off for new filings.

Downgrade removes the events of the two types (the older constraint cannot hold
them) and their keys from the stored cadence maps.

Revision ID: 20261214_w106q_stream_alerts
Revises: 20261213_w106p_live_topic_alerts
Create Date: 2026-12-14
"""

from __future__ import annotations

import json

import sqlalchemy as sa

from alembic import op

revision = "20261214_w106q_stream_alerts"
down_revision = "20261213_w106p_live_topic_alerts"
branch_labels = None
depends_on = None

# Frozen at this revision, independent of subsequent notifier changes.
_PREVIOUS_EMAIL_TYPES = (
    "agenda_amendment",
    "agenda_changed",
    "agenda_published",
    "agenda_revised",
    "amendment_filed",
    "document_added",
    "document_removed",
    "document_revised",
    "fiscal_impact_posted",
    "hearing_scheduled",
    "important_action",
    "recommended_for_study",
    "status_changed",
    "topic_match",
    "vote_recorded",
)
_NEW_TYPES = ("watchlist_bill_added", "new_bill_filed")
_SUBSCRIBABLE_EVENT_TYPES = (*_PREVIOUS_EMAIL_TYPES, *_NEW_TYPES)
_HISTORY_TYPES = (
    "refile_detected",
    "agenda_posted",
    "action_added",
    "amendment_status_changed",
    "sponsor_changed",
    "version_added",
    "committee_referred",
)

# The new-account default before this revision (20261207_user_email_daily_brief).
_PREVIOUS_USER_DEFAULT: dict[str, str] = {
    "agenda_amendment": "daily",
    "agenda_changed": "daily",
    "agenda_published": "daily",
    "agenda_revised": "daily",
    "amendment_filed": "daily",
    "document_added": "off",
    "document_removed": "off",
    "document_revised": "off",
    "fiscal_impact_posted": "off",
    "hearing_scheduled": "immediate",
    "important_action": "daily",
    "recommended_for_study": "daily",
    "status_changed": "daily",
    "topic_match": "daily",
    "vote_recorded": "daily",
}
_USER_DEFAULT: dict[str, str] = {
    **_PREVIOUS_USER_DEFAULT,
    "watchlist_bill_added": "daily",
    "new_bill_filed": "off",
}

_NEW_BILL_INDEX = "uq_alert_events_new_bill_filed"
WATERMARK_NAME = "new_bill_filed"


def _alert_types(email_types: tuple[str, ...]) -> None:
    allowed = ", ".join(repr(t) for t in (*_HISTORY_TYPES, *email_types))
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.execute(
        "ALTER TABLE alert_events ADD CONSTRAINT ck_alert_events_type "
        f"CHECK (event_type IN ({allowed})) NOT VALID"
    )


def _user_default(mapping: dict[str, str]) -> None:
    payload = json.dumps(mapping, sort_keys=True)
    op.alter_column(
        "users", "email_event_cadences", server_default=sa.text(f"'{payload}'::jsonb")
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    _alert_types(_SUBSCRIBABLE_EVENT_TYPES)
    op.execute(
        f"CREATE UNIQUE INDEX {_NEW_BILL_INDEX} ON alert_events (bill_id) "
        "WHERE event_type = 'new_bill_filed'"
    )
    op.create_table(
        "alert_emit_watermarks",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column(
            "since", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.execute(
        sa.text("INSERT INTO alert_emit_watermarks (name, since) VALUES (:n, now())").bindparams(
            n=WATERMARK_NAME
        )
    )
    _user_default(_USER_DEFAULT)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    _user_default(_PREVIOUS_USER_DEFAULT)
    op.drop_table("alert_emit_watermarks")
    # Ledger rows and receipts of these events go with them (ON DELETE CASCADE).
    op.execute(
        "DELETE FROM alert_events WHERE event_type IN ('watchlist_bill_added', 'new_bill_filed')"
    )
    op.execute(f"DROP INDEX IF EXISTS {_NEW_BILL_INDEX}")
    _alert_types(_PREVIOUS_EMAIL_TYPES)
    for table, column in (
        ("users", "email_event_cadences"),
        ("email_subscribers", "event_cadences"),
    ):
        for event_type in _NEW_TYPES:
            op.execute(
                f"UPDATE {table} SET {column} = {column} - '{event_type}' "
                f"WHERE jsonb_exists({column}, '{event_type}')"
            )
