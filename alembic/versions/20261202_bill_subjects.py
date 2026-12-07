"""Add canonical Arkansas subject slugs and their bill filter index."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261202_bill_subjects"
down_revision = "20261202_review_note_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "bills",
        sa.Column("subjects", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"),
    )
    op.create_index("ix_bills_subjects", "bills", ["subjects"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_index("ix_bills_subjects", table_name="bills")
    op.drop_column("bills", "subjects")
