"""Per-subscriber email cadence + event-type allowlist.

Two axes on both recipient populations (`users` for app accounts,
`tenant_watch_settings` for synced tenant routing):

- `*_cadence` — how often mail may leave. Stored and validated here only; the
  notifier does not read it until Story 3.3 lands the digest drain. Gating on
  it earlier would hand a daily/weekly subscriber's events to the 48h
  retirement sweep, which is silent mail loss.
- `*_event_types` — a JSONB allowlist of event types. NULL means "all
  emailable types", which is exactly today's behavior, so the server defaults
  below leave every existing row's mail unchanged.

Revision ID: 0040_email_cadence_and_types
Revises: 0039_bill_version_retrieved_at
Create Date: 2026-07-31
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0040_email_cadence_and_types"
down_revision = "0039_bill_version_retrieved_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # server_default backfills existing rows to 'immediate' at DDL time —
    # that IS today's behavior, so nothing about anyone's mail changes.
    op.add_column(
        "users",
        sa.Column(
            "email_cadence",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'immediate'"),
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "email_event_types",
            JSONB,
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_users_email_cadence",
        "users",
        "email_cadence IN ('immediate', 'daily', 'weekly')",
    )
    # The allowlist is read with jsonb_exists(); an object or scalar in this
    # column would mis-gate mail rather than fail loudly. Arrays only.
    op.create_check_constraint(
        "ck_users_email_event_types_array",
        "users",
        "email_event_types IS NULL OR jsonb_typeof(email_event_types) = 'array'",
    )

    op.add_column(
        "tenant_watch_settings",
        sa.Column(
            "notify_cadence",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'immediate'"),
        ),
    )
    op.add_column(
        "tenant_watch_settings",
        sa.Column(
            "notify_event_types",
            JSONB,
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_tws_notify_cadence",
        "tenant_watch_settings",
        "notify_cadence IN ('immediate', 'daily', 'weekly')",
    )
    op.create_check_constraint(
        "ck_tws_notify_event_types_array",
        "tenant_watch_settings",
        "notify_event_types IS NULL OR jsonb_typeof(notify_event_types) = 'array'",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_tws_notify_event_types_array", "tenant_watch_settings", type_="check"
    )
    op.drop_constraint(
        "ck_tws_notify_cadence", "tenant_watch_settings", type_="check"
    )
    op.drop_column("tenant_watch_settings", "notify_event_types")
    op.drop_column("tenant_watch_settings", "notify_cadence")
    op.drop_constraint("ck_users_email_event_types_array", "users", type_="check")
    op.drop_constraint("ck_users_email_cadence", "users", type_="check")
    op.drop_column("users", "email_event_types")
    op.drop_column("users", "email_cadence")
