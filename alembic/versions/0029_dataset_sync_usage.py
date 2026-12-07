"""legiscan_dataset_sync + legiscan_api_usage.

Spine Phase 1 rails for the MS LegiScan bulk-dataset ingester:
  - legiscan_dataset_sync: per-session dataset_hash watermark so an unchanged
    dataset costs zero getDataset pulls per weekly cycle.
  - legiscan_api_usage: month-keyed call counter for the SHARED 30k/month
    LegiScan key (80% alarm in workers/legiscan_usage.py).

Revision ID: 0029_dataset_sync_usage
Revises: 0028_anomalies_jurisdiction
Create Date: 2026-06-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0029_dataset_sync_usage"
down_revision = "0028_anomalies_jurisdiction"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "legiscan_dataset_sync",
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("dataset_hash", sa.String(64), nullable=False),
        sa.Column("dataset_date", sa.Date(), nullable=True),
        sa.Column(
            "last_pulled_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["session_id"], ["sessions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_table(
        "legiscan_api_usage",
        sa.Column("month", sa.String(7), nullable=False),  # 'YYYY-MM'
        sa.Column(
            "calls", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("month"),
    )


def downgrade() -> None:
    op.drop_table("legiscan_api_usage")
    op.drop_table("legiscan_dataset_sync")
