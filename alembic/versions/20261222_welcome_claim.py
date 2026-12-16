"""Claim the first sign-in shortcut once, even across browser tabs or replicas."""

import sqlalchemy as sa

from alembic import op

revision = "20261222_welcome_claim"
down_revision = "20261222_lead_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.add_column(
        "self_serve_onboarding_sends",
        sa.Column("welcome_claimed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("self_serve_onboarding_sends", "welcome_claimed_at")
