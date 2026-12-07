"""amendment_status — status column on amendments, derived from action history

Adds `amendments.status` (string enum-ish: filed | adopted | rejected |
withdrawn) and drops the always-false `adopted` boolean — the FTP feed never
populated it, so every row reads false, and the rig was rendering "Pending"
for amendments that had in fact been adopted, withdrawn or rejected. The
ingester's new `_refresh_amendment_status` pass parses BillAction descriptions
("Amendment #N read the first time, rules suspended, read the second time and
adopted, ordered engrossed.", "Amendment #N withdrawn", etc.) and writes the
derived state here.

Revision ID: 0017_amendment_status
Revises: 0016_html_agenda_source
Create Date: 2026-05-24

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0017_amendment_status"
down_revision: str | None = "0016_html_agenda_source"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "amendments",
        sa.Column(
            "status",
            sa.String(16),
            nullable=False,
            server_default="filed",
        ),
    )
    op.create_index("ix_amendments_status", "amendments", ["status"])

    # Backfill: every existing row's `adopted` is false (the ingester always
    # wrote false), so default 'filed' is already correct. No data migration
    # needed before dropping the column.
    op.drop_column("amendments", "adopted")


def downgrade() -> None:
    op.add_column(
        "amendments",
        sa.Column(
            "adopted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    # Best-effort restoration: rows with status='adopted' get adopted=true.
    op.execute("UPDATE amendments SET adopted = (status = 'adopted')")
    op.drop_index("ix_amendments_status", table_name="amendments")
    op.drop_column("amendments", "status")
