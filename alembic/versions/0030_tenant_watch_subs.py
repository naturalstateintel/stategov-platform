"""Tenant watch subscriptions — the stage-2 watchlists substrate contract.

The StateGov app owns watchlist contents (app DB); the substrate holds only a
derived, tenant-keyed subscription set so its detectors can fire tenant-scoped
alerts (spec: stategov-app docs/plans/2026-06-11-watchlists-design.md §Substrate
contract). `tenant_key` is the APP's tenant id — an opaque string, deliberately
NOT a FK to this repo's own `tenants` table (the substrate stays org-ignorant).

- tenant_watch_subscriptions: one row per app watchlist_item, keyed by the
  app's item uuid (= subscription_item_id on emitted events). Declaratively
  replaced by PUT /api/tenants/{tenant_key}/watch-subscriptions.
- tenant_watch_settings: per-tenant notify_emails (email fan-out is a later
  pass; stored now so the PUT contract is stable).
- alert_events grows tenant_key + subscription_item_id; user_id goes nullable
  (tenant-keyed rows have no user). Scope check updated so every row is keyed
  to a user OR a tenant. event_type check gains 'topic_match'.

Revision ID: 0030_tenant_watch_subs
Revises: 0029_dataset_sync_usage
Create Date: 2026-06-12
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID


revision = "0030_tenant_watch_subs"
down_revision = "0029_dataset_sync_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tenant_watch_subscriptions",
        # The app's watchlist_item.id — also the subscription_item_id stamped
        # on every alert_event this subscription fires.
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_key", sa.Text, nullable=False),
        # The app's watchlist id — opaque; lets the app label alert rows with
        # the list name without a second lookup.
        sa.Column("watchlist_id", sa.Text, nullable=True),
        sa.Column("item_type", sa.String(16), nullable=False),
        sa.Column("jurisdiction", sa.String(8), nullable=False),
        sa.Column(
            "bill_id",
            UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "committee_id",
            UUID(as_uuid=True),
            sa.ForeignKey("committees.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("topic_terms", JSONB, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "item_type IN ('bill', 'committee', 'topic')",
            name="ck_tws_item_type",
        ),
        sa.CheckConstraint(
            "(item_type = 'bill' AND bill_id IS NOT NULL)"
            " OR (item_type = 'committee' AND committee_id IS NOT NULL)"
            " OR (item_type = 'topic' AND topic_terms IS NOT NULL)",
            name="ck_tws_ref_matches_type",
        ),
    )
    op.create_index("ix_tws_tenant", "tenant_watch_subscriptions", ["tenant_key"])
    op.create_index("ix_tws_bill", "tenant_watch_subscriptions", ["bill_id"])
    op.create_index("ix_tws_committee", "tenant_watch_subscriptions", ["committee_id"])
    op.create_index("ix_tws_item_type", "tenant_watch_subscriptions", ["item_type"])

    op.create_table(
        "tenant_watch_settings",
        sa.Column("tenant_key", sa.Text, primary_key=True),
        sa.Column(
            "notify_emails", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    # Outbox: tenant-keyed rows. user_id becomes nullable; every event must be
    # keyed to a user or a tenant.
    op.add_column("alert_events", sa.Column("tenant_key", sa.Text, nullable=True))
    op.add_column(
        "alert_events",
        sa.Column(
            "subscription_item_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                "tenant_watch_subscriptions.id", ondelete="SET NULL"
            ),
            nullable=True,
        ),
    )
    op.alter_column("alert_events", "user_id", nullable=True)
    op.create_check_constraint(
        "ck_alert_events_keyed",
        "alert_events",
        "user_id IS NOT NULL OR tenant_key IS NOT NULL",
    )
    op.create_index(
        "ix_alert_events_tenant",
        "alert_events",
        ["tenant_key"],
        postgresql_where=sa.text("tenant_key IS NOT NULL"),
    )

    # event_type check gains 'topic_match'.
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        "event_type IN ('status_changed', 'hearing_scheduled', "
        "'vote_recorded', 'refile_detected', 'agenda_posted', "
        "'action_added', 'amendment_filed', 'amendment_status_changed', "
        "'sponsor_changed', 'version_added', 'committee_referred', "
        "'agenda_changed', 'agenda_amendment', 'topic_match')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_alert_events_type", "alert_events", type_="check")
    op.create_check_constraint(
        "ck_alert_events_type",
        "alert_events",
        "event_type IN ('status_changed', 'hearing_scheduled', "
        "'vote_recorded', 'refile_detected', 'agenda_posted', "
        "'action_added', 'amendment_filed', 'amendment_status_changed', "
        "'sponsor_changed', 'version_added', 'committee_referred', "
        "'agenda_changed', 'agenda_amendment')",
    )
    op.drop_index("ix_alert_events_tenant", table_name="alert_events")
    op.drop_constraint("ck_alert_events_keyed", "alert_events", type_="check")
    op.alter_column("alert_events", "user_id", nullable=False)
    op.drop_column("alert_events", "subscription_item_id")
    op.drop_column("alert_events", "tenant_key")
    op.drop_table("tenant_watch_settings")
    op.drop_index("ix_tws_item_type", table_name="tenant_watch_subscriptions")
    op.drop_index("ix_tws_committee", table_name="tenant_watch_subscriptions")
    op.drop_index("ix_tws_bill", table_name="tenant_watch_subscriptions")
    op.drop_index("ix_tws_tenant", table_name="tenant_watch_subscriptions")
    op.drop_table("tenant_watch_subscriptions")
