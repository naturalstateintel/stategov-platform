"""Add amendments.pdf_url and amendment_texts table.

Revision ID: 20261203_amendment_texts
Revises: 20261202_editorial_overlays
Create Date: 2026-12-03
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261203_amendment_texts"
down_revision = "20261202_editorial_overlays"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.add_column(
        "amendments",
        sa.Column("pdf_url", sa.String(length=512), nullable=True),
    )
    op.create_table(
        "amendment_texts",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "amendment_id",
            sa.UUID(),
            sa.ForeignKey("amendments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("pdf_url", sa.String(length=512), nullable=True),
        sa.Column("source_sha256", sa.String(length=64), nullable=True),
        sa.Column("object_key", sa.String(length=512), nullable=True),
        sa.Column(
            "text_content",
            sa.Text(),
            nullable=False,
            server_default="",
        ),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column(
            "extract_status",
            sa.String(length=16),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("amendment_id", name="uq_amendment_texts_amendment"),
    )
    op.create_index(
        "ix_amendment_texts_amendment_id",
        "amendment_texts",
        ["amendment_id"],
    )
    op.create_index(
        "ix_amendment_texts_extract_status",
        "amendment_texts",
        ["extract_status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_amendment_texts_extract_status", table_name="amendment_texts"
    )
    op.drop_index(
        "ix_amendment_texts_amendment_id", table_name="amendment_texts"
    )
    op.drop_table("amendment_texts")
    op.drop_column("amendments", "pdf_url")
