"""bill_version_texts — extracted full text of published bill versions

The substrate for embedding bill text in-app and for version-to-version
redline diffs. One row per `bill_versions` row (1:1). Raw PDF bytes are
archived to object storage (`object_key`); the extracted text is denormalized
here so the read path never round-trips to the bucket.

Populated by `workers/version_text_ingester` from `bill_versions.pdf_url`
(the official ArkLeg state_link — a free direct fetch, no LegiScan budget).

Revision ID: 0024_bill_version_texts
Revises: 0023_legiscan_bill_versions
Create Date: 2026-06-05
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024_bill_version_texts"
down_revision: str | None = "0023_legiscan_bill_versions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bill_version_texts",
        sa.Column(
            "id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "bill_version_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bill_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("object_key", sa.Text, nullable=True),
        sa.Column("source_url", sa.Text, nullable=True),
        sa.Column("pdf_sha256", sa.String(64), nullable=True),
        sa.Column(
            "text_content", sa.Text, nullable=False, server_default=""
        ),
        sa.Column(
            "char_count", sa.Integer, nullable=False, server_default="0"
        ),
        sa.Column(
            "extract_status",
            sa.String(16),
            nullable=False,
            server_default="ok",
        ),
        sa.Column("extractor", sa.String(32), nullable=True),
        sa.Column(
            "extracted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_unique_constraint(
        "uq_bill_version_texts_version",
        "bill_version_texts",
        ["bill_version_id"],
    )
    op.create_index(
        "ix_bill_version_texts_bill_version_id",
        "bill_version_texts",
        ["bill_version_id"],
    )
    op.create_index(
        "ix_bill_version_texts_extract_status",
        "bill_version_texts",
        ["extract_status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_bill_version_texts_extract_status", table_name="bill_version_texts"
    )
    op.drop_index(
        "ix_bill_version_texts_bill_version_id", table_name="bill_version_texts"
    )
    op.drop_constraint(
        "uq_bill_version_texts_version", "bill_version_texts", type_="unique"
    )
    op.drop_table("bill_version_texts")
