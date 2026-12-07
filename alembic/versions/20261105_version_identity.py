"""Preserve exact bill-version resolution and prior extraction revisions.

Revision ID: 20261105_version_identity
Revises: 20261105_alert_baselines
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261105_version_identity"
down_revision = "20261105_alert_baselines"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.add_column(
        "bill_version_texts", sa.Column("source_resolution", postgresql.JSONB(), nullable=True)
    )
    op.create_table(
        "bill_version_text_revisions",
        sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "bill_version_id",
            sa.UUID(),
            sa.ForeignKey("bill_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("previous", postgresql.JSONB(), nullable=False),
        sa.Column(
            "captured_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ix_bill_version_text_revisions_bill_version_id",
        "bill_version_text_revisions",
        ["bill_version_id"],
    )


def downgrade() -> None:
    op.drop_table("bill_version_text_revisions")
    op.drop_column("bill_version_texts", "source_resolution")
