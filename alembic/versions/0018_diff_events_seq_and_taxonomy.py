"""diff events seq + tracked_bills tag + expanded event_type taxonomy

Revision ID: 0018_diff_events_seq_taxonomy
Revises: 0017_amendment_status
Create Date: 2026-05-24
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0018_diff_events_seq_taxonomy"
down_revision = "0017_amendment_status"
branch_labels = None
depends_on = None


NEW_EVENT_TYPES = (
    "'status_changed'",
    "'hearing_scheduled'",
    "'vote_recorded'",
    "'refile_detected'",
    "'agenda_posted'",
    # v1 wide-net additions
    "'action_added'",
    "'amendment_filed'",
    "'amendment_status_changed'",
    "'sponsor_changed'",
    "'version_added'",
    "'committee_referred'",
    "'agenda_changed'",
)
OLD_EVENT_TYPES = (
    "'status_changed'",
    "'hearing_scheduled'",
    "'vote_recorded'",
    "'refile_detected'",
    "'agenda_posted'",
)


def upgrade() -> None:
    # NOTE: ADD COLUMN BIGSERIAL acquires ACCESS EXCLUSIVE on alert_events and
    # rewrites the table to populate seq values. Accepted for v1 because the
    # table is small; if alert_events grows large, refactor to a staged
    # add-nullable -> backfill -> NOT NULL approach.
    # BIGSERIAL UNIQUE creates an implicit unique index (alert_events_seq_key); no extra index needed.
    op.execute("ALTER TABLE alert_events ADD COLUMN seq BIGSERIAL UNIQUE NOT NULL")

    # alert_events: expand event_type CheckConstraint
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({', '.join(NEW_EVENT_TYPES)})",
    )

    # tracked_bills: add tag column (default 'monitor')
    op.add_column(
        "tracked_bills",
        sa.Column(
            "tag",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'monitor'"),
        ),
    )
    op.create_check_constraint(
        "ck_tracked_bills_tag",
        "tracked_bills",
        "tag IN ('for', 'against', 'monitor')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_tracked_bills_tag", "tracked_bills", type_="check")
    op.drop_column("tracked_bills", "tag")

    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        f"event_type IN ({', '.join(OLD_EVENT_TYPES)})",
    )

    op.execute("ALTER TABLE alert_events DROP COLUMN seq")
