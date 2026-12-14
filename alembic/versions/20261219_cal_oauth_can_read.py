"""Track read-access capability on `user_calendar_oauth` separately from write
capability so Google live-push connections can use only the non-sensitive
`calendar.app.created` scope without triggering an unverified sensitive-scope
warning or attempting primary-calendar reads.

Additive only.
"""

import sqlalchemy as sa

from alembic import op

revision = "20261219_cal_oauth_can_read"
down_revision = "20261216_cal_push_sync"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "ALTER TABLE user_calendar_oauth "
            "ADD COLUMN IF NOT EXISTS can_read BOOLEAN NOT NULL DEFAULT true"
        )
    )


def downgrade() -> None:
    op.drop_column("user_calendar_oauth", "can_read")
