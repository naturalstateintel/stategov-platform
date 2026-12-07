"""Store official bill fiscal statements and notify bill watchers."""

import json

import sqlalchemy as sa

from alembic import op

revision = "20261202_bill_fiscal_impacts"
down_revision = "20261202_bill_plain_caption"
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
    "hearing_scheduled",
    "important_action",
    "recommended_for_study",
    "status_changed",
    "topic_match",
    "vote_recorded",
)
_SUBSCRIBABLE_EVENT_TYPES = (*_PREVIOUS_EMAIL_TYPES, "fiscal_impact_posted")
_HISTORY_TYPES = (
    "refile_detected",
    "agenda_posted",
    "action_added",
    "amendment_status_changed",
    "sponsor_changed",
    "version_added",
    "committee_referred",
)
BACKFILL_USER_CADENCES_SQL = """
    UPDATE users SET email_event_cadences = email_event_cadences ||
        jsonb_build_object('fiscal_impact_posted', email_event_cadences->'document_added')
    WHERE jsonb_exists(email_event_cadences, 'document_added')
      AND NOT jsonb_exists(email_event_cadences, 'fiscal_impact_posted')
"""


def _alert_types(email_types: tuple[str, ...]) -> None:
    allowed = ", ".join(repr(t) for t in (*_HISTORY_TYPES, *email_types))
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.execute(
        "ALTER TABLE alert_events ADD CONSTRAINT ck_alert_events_type "
        f"CHECK (event_type IN ({allowed})) NOT VALID"
    )
    default = json.dumps(dict.fromkeys(email_types, "immediate"))
    op.alter_column("users", "email_event_cadences", server_default=sa.text(f"'{default}'::jsonb"))


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.create_table(
        "bill_fiscal_impacts",
        sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "bill_id", sa.UUID(), sa.ForeignKey("bills.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("agency", sa.Text()),
        sa.Column("posted_at", sa.Date()),
        sa.Column("cost_summary", sa.Text()),
        sa.Column("pdf_url", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text()),
        sa.Column("extracted_text", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("bill_id", "source_key", name="uq_bill_fiscal_impacts_source"),
        sa.CheckConstraint(
            "pdf_url LIKE 'https://arkleg.state.ar.us/%'", name="ck_bill_fiscal_impacts_url"
        ),
    )
    op.create_index("ix_bill_fiscal_impacts_bill_id", "bill_fiscal_impacts", ["bill_id"])
    # Separate identities: removing a tenant subscription sets its FK to NULL.
    for identity in ("user_id", "subscription_item_id"):
        op.execute(
            f"CREATE UNIQUE INDEX uq_fiscal_alert_{identity} ON alert_events "
            f"({identity}, bill_id, (payload->>'fiscal_impact_id'), (payload->>'content_hash')) "
            f"WHERE event_type = 'fiscal_impact_posted' AND {identity} IS NOT NULL"
        )
    _alert_types(_SUBSCRIBABLE_EVENT_TYPES)
    op.execute(BACKFILL_USER_CADENCES_SQL)
    op.execute("""
        UPDATE email_subscribers SET event_cadences = event_cadences ||
            jsonb_build_object('fiscal_impact_posted', event_cadences->'document_added')
        WHERE jsonb_exists(event_cadences, 'document_added')
          AND NOT jsonb_exists(event_cadences, 'fiscal_impact_posted')
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute("DELETE FROM alert_events WHERE event_type = 'fiscal_impact_posted'")
    _alert_types(_PREVIOUS_EMAIL_TYPES)
    for table, column in (
        ("users", "email_event_cadences"),
        ("email_subscribers", "event_cadences"),
    ):
        op.execute(
            f"UPDATE {table} SET {column} = {column} - 'fiscal_impact_posted' "
            f"WHERE jsonb_exists({column}, 'fiscal_impact_posted')"
        )
    for identity in ("user_id", "subscription_item_id"):
        op.drop_index(f"uq_fiscal_alert_{identity}", table_name="alert_events")
    op.drop_table("bill_fiscal_impacts")
