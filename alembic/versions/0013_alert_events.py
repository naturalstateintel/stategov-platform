"""alert_events — unify the bill+committee alert outbox

Per 2026-05-11 panel (operative's "build the unified pipeline once"):
rename `bill_alert_events` → `alert_events` and add a nullable
`committee_id` column so committee-keyed events (`agenda_posted`,
later `agenda_amended`, etc.) live in the same outbox as bill-keyed
events. Tracked legislators (Phase 1.6) will plug in the same way.

Schema changes:
- Rename table.
- Make `bill_id` nullable (committee-only events have no bill).
- Add `committee_id` UUID NULL with FK to `committees(id)`.
- Add scope CHECK: at least one of `bill_id` or `committee_id`.
- Broaden event_type CHECK to include `agenda_posted`.

Revision ID: 0013_alert_events
Revises: 0012_bill_actions_rcs
Create Date: 2026-05-11

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0013_alert_events"
down_revision: str | None = "0012_bill_actions_rcs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.rename_table("bill_alert_events", "alert_events")

    op.alter_column(
        "alert_events",
        "bill_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )

    op.add_column(
        "alert_events",
        sa.Column(
            "committee_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_alert_events_committee",
        "alert_events",
        "committees",
        ["committee_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_alert_events_committee_id",
        "alert_events",
        ["committee_id"],
        postgresql_where=sa.text("committee_id IS NOT NULL"),
    )

    op.drop_constraint("ck_bill_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        "event_type IN ('status_changed', 'hearing_scheduled', "
        "'vote_recorded', 'refile_detected', 'agenda_posted')",
    )

    op.create_check_constraint(
        "ck_alert_events_scope",
        "alert_events",
        "bill_id IS NOT NULL OR committee_id IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_constraint("ck_alert_events_scope", "alert_events", type_="check")
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_bill_alert_events_type",
        "alert_events",
        "event_type IN ('status_changed', 'hearing_scheduled', "
        "'vote_recorded', 'refile_detected')",
    )
    op.drop_index("ix_alert_events_committee_id", table_name="alert_events")
    op.drop_constraint(
        "fk_alert_events_committee", "alert_events", type_="foreignkey"
    )
    op.drop_column("alert_events", "committee_id")
    op.alter_column(
        "alert_events",
        "bill_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
    op.rename_table("alert_events", "bill_alert_events")
