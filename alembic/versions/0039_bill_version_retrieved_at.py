"""Record when a bill version's source document was actually retrieved.

`extracted_at` says when we parsed text out of the bytes; it is insert-only and
the ingester's upsert never refreshed it, so it cannot be read as a fetch time.
`retrieved_at` is stamped in Python at the moment of the HTTP attempt — success
OR failure — so an `error` row still says when we last tried to pull the
document off arkleg.

Existing rows are backfilled from their OWN `extracted_at`, which is honest
because today's insert-only path sets both within the same pass. If any row
somehow lacks one, the migration HALTS rather than inventing a timestamp.

Revision ID: 0039_bill_version_retrieved_at
Revises: 0038_bill_filed_by
Create Date: 2026-07-28
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0039_bill_version_retrieved_at"
down_revision = "0038_bill_filed_by"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Added WITHOUT a server_default on purpose: Postgres populates existing
    # rows with an ADD COLUMN default at DDL time, which would stamp every
    # historical row with now() — a fabricated retrieval time — and leave the
    # backfill below with nothing to do. The default is attached after the
    # backfill, so it only ever applies to future inserts.
    op.add_column(
        "bill_version_texts",
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE bill_version_texts SET retrieved_at = extracted_at "
        "WHERE extracted_at IS NOT NULL"
    )
    orphans = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM bill_version_texts WHERE retrieved_at IS NULL"
            )
        )
        .scalar_one()
    )
    if orphans:
        raise RuntimeError(
            f"{orphans} bill_version_texts row(s) have no extracted_at to "
            "backfill retrieved_at from. Refusing to invent a retrieval "
            "timestamp — resolve those rows first."
        )
    op.alter_column(
        "bill_version_texts",
        "retrieved_at",
        nullable=False,
        server_default=sa.func.now(),
    )


def downgrade() -> None:
    op.drop_column("bill_version_texts", "retrieved_at")
