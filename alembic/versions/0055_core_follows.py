"""Core follows: apps write follows straight into the alert tables (D22, 2026-10-26).

specs/legacy-app-retirement-blockers.md section 1. The alert tables become the
one list of what each signed-in user, firm (Clerk org) and email subscriber
follows. Apps write it through `api/follows.py` (Clerk-authenticated,
follows-only) instead of the legacy app's watch sync.

Additive only:

- tenant_watch_subscriptions.label: the follow's display label as the app
  saved it ("HB 1117", a committee name, a topic phrase), so an app reads the
  list back without a second lookup.
- tenant_watch_subscriptions.watchlist_label: the name of the group the follow
  sits in (a Floor client, a legacy watchlist).
- tenant_watch_subscriptions.legislator_ref + item_type 'legislator': a
  followed member, by the app's slug. Stored so the core holds the whole list;
  no alert detector reads it yet (the legacy sync never sent these either).
- tenant_watch_settings.superseded_by / superseded_at: set on a legacy app
  tenant once its follows are carried into the core's Clerk-keyed list. The
  notifier skips a superseded tenant, so a carried follow never mails twice.
  The legacy rows themselves stay as they are.

Revision ID: 0055_core_follows
Revises: 0054_money_watch_cache
Create Date: 2026-10-26
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0055_core_follows"
down_revision = "0054_money_watch_cache"
branch_labels = None
depends_on = None

_TYPES_OLD = "item_type IN ('bill', 'committee', 'topic', 'hearing')"
_TYPES_NEW = "item_type IN ('bill', 'committee', 'topic', 'hearing', 'legislator')"
_REFS_OLD = (
    "(item_type = 'bill' AND bill_id IS NOT NULL)"
    " OR (item_type = 'committee' AND committee_id IS NOT NULL)"
    " OR (item_type = 'topic' AND topic_terms IS NOT NULL)"
    " OR (item_type = 'hearing' AND scheduled_meeting_id IS NOT NULL)"
)
_REFS_NEW = _REFS_OLD + " OR (item_type = 'legislator' AND legislator_ref IS NOT NULL)"


def upgrade() -> None:
    op.add_column("tenant_watch_subscriptions", sa.Column("label", sa.Text(), nullable=True))
    op.add_column(
        "tenant_watch_subscriptions", sa.Column("watchlist_label", sa.Text(), nullable=True)
    )
    op.add_column(
        "tenant_watch_subscriptions", sa.Column("legislator_ref", sa.Text(), nullable=True)
    )
    op.drop_constraint("ck_tws_item_type", "tenant_watch_subscriptions", type_="check")
    op.create_check_constraint("ck_tws_item_type", "tenant_watch_subscriptions", _TYPES_NEW)
    op.drop_constraint("ck_tws_ref_matches_type", "tenant_watch_subscriptions", type_="check")
    op.create_check_constraint("ck_tws_ref_matches_type", "tenant_watch_subscriptions", _REFS_NEW)

    op.add_column("tenant_watch_settings", sa.Column("superseded_by", sa.Text(), nullable=True))
    op.add_column(
        "tenant_watch_settings",
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tenant_watch_settings", "superseded_at")
    op.drop_column("tenant_watch_settings", "superseded_by")
    op.execute("DELETE FROM tenant_watch_subscriptions WHERE item_type = 'legislator'")
    op.drop_constraint("ck_tws_ref_matches_type", "tenant_watch_subscriptions", type_="check")
    op.create_check_constraint("ck_tws_ref_matches_type", "tenant_watch_subscriptions", _REFS_OLD)
    op.drop_constraint("ck_tws_item_type", "tenant_watch_subscriptions", type_="check")
    op.create_check_constraint("ck_tws_item_type", "tenant_watch_subscriptions", _TYPES_OLD)
    op.drop_column("tenant_watch_subscriptions", "legislator_ref")
    op.drop_column("tenant_watch_subscriptions", "watchlist_label")
    op.drop_column("tenant_watch_subscriptions", "label")
