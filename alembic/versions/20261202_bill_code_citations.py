"""Index explicit Arkansas Code citations per bill version."""

import sqlalchemy as sa

from alembic import op

revision = "20261202_bill_code_citations"
down_revision = "20261202_agenda_deferred_flags"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bill_code_citations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "bill_id", sa.Uuid(), sa.ForeignKey("bills.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "bill_version_id",
            sa.Uuid(),
            sa.ForeignKey("bill_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("chapter", sa.Text(), nullable=False),
        sa.Column("section", sa.Text(), nullable=False),
        sa.Column("citation", sa.Text(), nullable=False),
        sa.Column("action_verb", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "bill_version_id", "citation", name="uq_bill_code_citations_version_citation"
        ),
    )
    for name, columns in (
        ("location", ["title", "chapter", "section"]),
        ("bill_id", ["bill_id"]),
        ("citation", ["citation"]),
    ):
        op.create_index(f"ix_bill_code_citations_{name}", "bill_code_citations", columns)


def downgrade() -> None:
    op.drop_table("bill_code_citations")
