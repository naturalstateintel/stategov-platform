"""anomalies table — anomaly-feed surface

One row per surfaced anomaly. `rule` names the detector (sponsor_surge,
later late_filed / topic_surge / etc). `payload` carries rule-specific
context. Idempotency is enforced per-rule by check-before-insert in
the detector code, not a UNIQUE constraint, since each rule defines
its own freshness window.

Revision ID: 0010_anomalies
Revises: 0009_tracked_committees
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0010_anomalies"
down_revision: str | None = "0009_tracked_committees"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "anomalies",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("rule", sa.String(64), nullable=False),
        sa.Column(
            "surfaced_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_index("ix_anomalies_rule", "anomalies", ["rule"])
    op.create_index(
        "ix_anomalies_surfaced_at",
        "anomalies",
        [sa.text("surfaced_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_anomalies_surfaced_at", table_name="anomalies")
    op.drop_index("ix_anomalies_rule", table_name="anomalies")
    op.drop_table("anomalies")
