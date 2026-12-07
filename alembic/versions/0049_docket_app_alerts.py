"""Docket app alerts: push devices, follows and sent alerts.

This is app product state, not legislative fact, so it lives in its own
schema, docket_app, apart from the substrate's public tables. Tal to review
whether it should move to an app-owned database later (see the contract).
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0049_docket_app_alerts"
down_revision = "0048_docket_freshness"
branch_labels = None
depends_on = None

S = "docket_app"


def _ts(name: str, nullable: bool = False) -> sa.Column:
    if nullable:
        return sa.Column(name, sa.DateTime(timezone=True), nullable=True)
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def upgrade():
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {S}")
    op.create_table(
        "devices",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("expo_token", sa.String(length=200), nullable=False),
        sa.Column("platform", sa.String(length=16), nullable=True),
        sa.Column("zip", sa.String(length=5), nullable=True),
        sa.Column(
            "prefs",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        _ts("disabled_at", nullable=True),
        sa.Column("disabled_reason", sa.Text(), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("expo_token"),
        schema=S,
    )
    op.create_table(
        "follows",
        sa.Column("device_id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("target_id", sa.UUID(), nullable=False),
        _ts("created_at"),
        sa.ForeignKeyConstraint(["device_id"], [f"{S}.devices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("device_id", "kind", "target_id"),
        schema=S,
    )
    op.create_index("ix_docket_app_follows_target", "follows", ["target_id"], schema=S)
    op.create_table(
        "sent_alerts",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("device_id", sa.UUID(), nullable=False),
        sa.Column("alert_key", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("item_id", sa.UUID(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        # queued | ok | error
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("ticket_id", sa.String(length=120), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        _ts("created_at"),
        sa.ForeignKeyConstraint(["device_id"], [f"{S}.devices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("device_id", "alert_key", name="uq_docket_app_sent_device_key"),
        schema=S,
    )


def downgrade():
    op.drop_table("sent_alerts", schema=S)
    op.drop_table("follows", schema=S)
    op.drop_table("devices", schema=S)
    op.execute(f"DROP SCHEMA IF EXISTS {S}")
