"""bill_watchers — one watcher source for every bill emitter (stage 4).

The bill emitters joined `tracked_bills` directly, so only per-user tracking
produced bill events; tenant watch subscriptions (0030) got topic/committee
detectors but bills stayed on the app's dual-write bridge. This view unions
both watcher populations so every bill emitter fires for both with one join:

    user rows:   (user_id, NULL, NULL, bill_id, tracked-since)
    tenant rows: (NULL, tenant_key, subscription_item_id, bill_id, sub-since)

`watcher_since` powers the tenant no-backfill gates: a subscription for an
old bill must not replay its history as fresh events (the HB1030 lesson).
Per-user rows keep their existing semantics (track_bill's baseline mechanism
covers them); the gates apply to tenant rows only.

Revision ID: 0031_bill_watchers_view
Revises: 0030_tenant_watch_subs
Create Date: 2026-06-12
"""
from __future__ import annotations

from alembic import op


revision = "0031_bill_watchers_view"
down_revision = "0030_tenant_watch_subs"
branch_labels = None
depends_on = None

VIEW_SQL = """
CREATE VIEW bill_watchers AS
SELECT
    tb.user_id,
    NULL::text  AS tenant_key,
    NULL::uuid  AS subscription_item_id,
    tb.bill_id,
    tb.created_at AS watcher_since
FROM tracked_bills tb
UNION ALL
SELECT
    NULL::uuid,
    s.tenant_key,
    s.id,
    s.bill_id,
    s.created_at
FROM tenant_watch_subscriptions s
WHERE s.item_type = 'bill'
"""


def upgrade() -> None:
    op.execute(VIEW_SQL)
    # Tenant email fan-out: the app syncs member CLERK IDS (not emails) so the
    # substrate resolves email + email_enabled at SEND time — opt-in stays
    # enforced where it lives (users.email_enabled), always fresh.
    op.execute(
        "ALTER TABLE tenant_watch_settings "
        "ADD COLUMN notify_clerk_user_ids JSONB NOT NULL DEFAULT '[]'::jsonb"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE tenant_watch_settings DROP COLUMN notify_clerk_user_ids")
    op.execute("DROP VIEW IF EXISTS bill_watchers")
