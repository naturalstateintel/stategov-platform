"""legiscan bill-version ingest support

Prepares `bill_versions` to be populated from the LegiScan Pull API and adds
a small `legiscan_bill_sync` watermark table for change_hash-gated polling.

`bill_versions` changes:
  - add `doc_id` (LegiScan's stable per-document id) as the real idempotency
    key. LegiScan can issue two texts of the SAME `type`/version_label for one
    bill (e.g. engrossed in both chambers), which would silently collide on the
    old `(bill_id, version_label)` unique. doc_id is unique per document, so it
    is the correct upsert anchor.
  - DROP `uq_bill_versions_natural` (bill_id, version_label) so same-label
    versions can coexist; ADD `uq_bill_versions_doc_id` (doc_id).
  - doc_id is NULLABLE (Postgres unique allows multiple NULLs) so a future
    non-LegiScan source without a doc_id stays valid.

`legiscan_bill_sync` (new): one row per LegiScan bill_id we've seen in the AR
masterlist. `change_hash` holds the masterlist hash as of our last SUCCESSFUL
version ingest (NULL until first) — the diff token that lets the ingester
re-fetch only bills that actually changed, keeping us well under LegiScan's
30k-query/month cap.

Revision ID: 0023_legiscan_bill_versions
Revises: 0022_committee_members
Create Date: 2026-05-31
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0023_legiscan_bill_versions"
down_revision = "0022_committee_members"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # --- bill_versions: doc_id becomes the natural key ---------------------
    op.add_column(
        "bill_versions",
        sa.Column("doc_id", sa.BigInteger(), nullable=True),
    )
    op.drop_constraint(
        "uq_bill_versions_natural", "bill_versions", type_="unique"
    )
    op.create_unique_constraint(
        "uq_bill_versions_doc_id", "bill_versions", ["doc_id"]
    )

    # --- legiscan_bill_sync: change_hash watermark ------------------------
    op.create_table(
        "legiscan_bill_sync",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("legiscan_bill_id", sa.BigInteger(), nullable=False),
        sa.Column("legiscan_session_id", sa.Integer(), nullable=False),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="SET NULL"),
            nullable=True,
        ),
        # change_hash as of last SUCCESSFUL version ingest; NULL until first.
        sa.Column("change_hash", sa.String(64), nullable=True),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "last_synced_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "legiscan_bill_id", name="uq_legiscan_bill_sync_billid"
        ),
    )
    op.create_index(
        "ix_legiscan_bill_sync_bill_id", "legiscan_bill_sync", ["bill_id"]
    )


def downgrade() -> None:
    op.drop_index(
        "ix_legiscan_bill_sync_bill_id", table_name="legiscan_bill_sync"
    )
    op.drop_table("legiscan_bill_sync")

    op.drop_constraint(
        "uq_bill_versions_doc_id", "bill_versions", type_="unique"
    )
    op.create_unique_constraint(
        "uq_bill_versions_natural",
        "bill_versions",
        ["bill_id", "version_label"],
    )
    op.drop_column("bill_versions", "doc_id")
