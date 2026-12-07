"""bill_versions — bill text / version history table

Adds `bill_versions` to track each publicly-posted version of a bill
(introduced, engrossed, enrolled, etc.) with a PDF URL and filing date.
No FTP ingester exists for this data yet; the table provides the substrate
for `version_added` alert events once an ingester is wired.

Columns:
  id              UUID PK
  bill_id         FK → bills.id CASCADE
  version_label   e.g. "Introduced", "Engrossed", "Enrolled"
  pdf_url         public URL to the PDF for this version (nullable)
  filed_date      date this version was posted (nullable)
  created_at      row creation timestamp

Unique on (bill_id, version_label) — one canonical row per version label
per bill.

Revision ID: 0019_bill_versions
Revises: 0018_diff_events_seq_taxonomy
Create Date: 2026-05-24
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019_bill_versions"
down_revision: str | None = "0018_diff_events_seq_taxonomy"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bill_versions",
        sa.Column(
            "id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "bill_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version_label", sa.String(64), nullable=False),
        sa.Column("pdf_url", sa.Text, nullable=True),
        sa.Column("filed_date", sa.Date, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_unique_constraint(
        "uq_bill_versions_natural",
        "bill_versions",
        ["bill_id", "version_label"],
    )
    op.create_index("ix_bill_versions_bill_id", "bill_versions", ["bill_id"])


def downgrade() -> None:
    op.drop_index("ix_bill_versions_bill_id", table_name="bill_versions")
    op.drop_constraint("uq_bill_versions_natural", "bill_versions", type_="unique")
    op.drop_table("bill_versions")
