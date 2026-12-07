"""Store a short, plain-English caption on each bill."""

import sqlalchemy as sa

from alembic import op

revision = "20261202_bill_plain_caption"
down_revision = "20261202_committee_actions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("bills", sa.Column("plain_caption", sa.String(200), nullable=True))


def downgrade() -> None:
    op.drop_column("bills", "plain_caption")
