"""users.email_enabled — account-level email opt-in (default OFF).

Tracked-bill alerts always show in-app; this flag governs whether they are
ALSO emailed. Defaults false so no existing user gets surprise email — they
opt in from the account page. With the notifier's recency floor, this is the
guard that prevents the historical-outbox email flood (2026-06-09).

Server-default 'false' so the column backfills cleanly on every existing row.

Revision ID: 0027_user_email_enabled
Revises: 0026_agenda_refetch_amendment
Create Date: 2026-06-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0027_user_email_enabled"
down_revision = "0026_agenda_refetch_amendment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "email_enabled",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "email_enabled")
