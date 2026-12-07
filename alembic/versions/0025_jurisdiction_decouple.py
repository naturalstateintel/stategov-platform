"""jurisdiction decouple — scope globally-unique keys per state

Three tables carried GLOBAL unique constraints that would collide the moment a
second state's data lands:

  - sessions.code                   (uq_sessions_code)            e.g. "2025R"
  - legislators.arkleg_member_id    (uq_legislators_arkleg_member_id)
  - scheduled_meetings.arkleg_meeting_id (uq_scheduled_meetings_arkleg_meeting_id)

Everything else is already transitively scoped by session_id (bills, committees,
agendas) or by a UUID FK (roll_call_votes via bill_id), so it doesn't collide.

This migration adds a `jurisdiction` column (String(8)) to the three tables with
server_default 'AR' — so all existing rows backfill to AR AND the AR ingester
keeps inserting without any code change — and rewrites each global unique as a
composite (jurisdiction, <key>). No columns are renamed (renames are out of
scope per repo CLAUDE.md and have a larger blast radius into the API/app/MCP).

Reversible. Inert until a non-AR ingester explicitly writes jurisdiction != 'AR'.

Revision ID: 0025_jurisdiction_decouple
Revises: 0024_bill_version_texts
Create Date: 2026-06-05
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0025_jurisdiction_decouple"
down_revision: str | None = "0024_bill_version_texts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, old single-col unique name, new composite name, scoped column)
_JURIS = [
    ("sessions", "uq_sessions_code", "uq_sessions_jurisdiction_code", "code"),
    (
        "legislators",
        "uq_legislators_arkleg_member_id",
        "uq_legislators_jurisdiction_member",
        "arkleg_member_id",
    ),
    (
        "scheduled_meetings",
        "uq_scheduled_meetings_arkleg_meeting_id",
        "uq_scheduled_meetings_jurisdiction_meeting",
        "arkleg_meeting_id",
    ),
]


def upgrade() -> None:
    for table, old_uq, new_uq, col in _JURIS:
        op.add_column(
            table,
            sa.Column(
                "jurisdiction",
                sa.String(8),
                nullable=False,
                server_default="AR",
            ),
        )
        op.create_index(
            f"ix_{table}_jurisdiction", table, ["jurisdiction"]
        )
        op.drop_constraint(old_uq, table, type_="unique")
        op.create_unique_constraint(new_uq, table, ["jurisdiction", col])


def downgrade() -> None:
    for table, old_uq, new_uq, col in reversed(_JURIS):
        op.drop_constraint(new_uq, table, type_="unique")
        op.create_unique_constraint(old_uq, table, [col])
        op.drop_index(f"ix_{table}_jurisdiction", table_name=table)
        op.drop_column(table, "jurisdiction")
