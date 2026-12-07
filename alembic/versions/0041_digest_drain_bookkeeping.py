"""Cadence bookkeeping: when each subscriber last received a digest.

Story 3.3 withholds non-`immediate` subscribers from the per-event passes and
drains their undispatched events into one digest once their window elapses.
That needs a "last digest sent" clock per subscriber, on both recipient
populations (`users`, `tenant_watch_settings`).

NULL means "never sent" and therefore "due now" — so a subscriber who switches
off `immediate` gets their first digest on the next poll rather than waiting a
full window with mail withheld.

These columns are BOOKKEEPING only: they answer *when* a subscriber was last
mailed, never *whether* a given row was delivered. `alert_events.dispatched_at`
remains the sole delivery record.

Revision ID: 0041_digest_drain_bookkeeping
Revises: 0040_email_cadence_and_types
Create Date: 2026-07-31
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0041_digest_drain_bookkeeping"
down_revision = "0040_email_cadence_and_types"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable with no server_default: existing rows read as "never sent",
    # which is the correct due-now semantics for anyone already on a
    # non-immediate cadence when this lands.
    op.add_column(
        "users",
        sa.Column(
            "email_last_digest_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.add_column(
        "tenant_watch_settings",
        sa.Column(
            "notify_last_digest_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("tenant_watch_settings", "notify_last_digest_at")
    op.drop_column("users", "email_last_digest_at")
