"""Durable suppression/provenance for explicitly restored historical actions.

No FK cascade: normal action refresh deletes/reinserts stable UUIDs, and an
obsolete baseline remains useful provenance after a correction creates a new ID.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0046_ar_action_import_baselines"
down_revision = "0045_signup_selections"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "bill_action_import_baselines",
        sa.Column("action_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("source_uri", sa.Text(), nullable=False),
        sa.Column(
            "imported_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade():
    op.drop_table("bill_action_import_baselines")
