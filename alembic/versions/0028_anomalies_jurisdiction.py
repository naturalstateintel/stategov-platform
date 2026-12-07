"""anomalies.jurisdiction — scope the anomaly feed per state.

The anomalies table predates multi-state: rows carry only payload-JSON links,
so once a second state's sponsors/votes land the detectors would mix states
and the feed couldn't be cleaned up after the fact. Add a jurisdiction column
(String(8), server_default 'AR') so every existing row backfills to AR
in-place, every detector INSERT stamps its scope, and /api/anomalies can
filter. Mirrors 0025_jurisdiction_decouple's column shape.

Revision ID: 0028_anomalies_jurisdiction
Revises: 0027_user_email_enabled
Create Date: 2026-06-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0028_anomalies_jurisdiction"
down_revision = "0027_user_email_enabled"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "anomalies",
        sa.Column(
            "jurisdiction",
            sa.String(8),
            nullable=False,
            server_default="AR",
        ),
    )
    op.create_index("ix_anomalies_jurisdiction", "anomalies", ["jurisdiction"])


def downgrade() -> None:
    op.drop_index("ix_anomalies_jurisdiction", table_name="anomalies")
    op.drop_column("anomalies", "jurisdiction")
