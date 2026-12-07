"""committee_relink: AR session dates, then link each meeting and agenda to
the committee row of the session in effect on its date.

Since 2026-09-04 the ingester linked every meeting and agenda it saw to the
lexicographically latest session's committee row (2027R), including meetings
from years back. Tal ruled on 2026-10-27: link by date instead.

1. Session dates. Convene and sine die dates for the AR sessions, each cited
   in the new `sessions.dates_source` column. All come from the PDFs on the
   arkleg.state.ar.us Session Documents page (/Bills/SessionDocuments). An
   end date no source states stays null. 2026F is a fiscal session
   ("95th General Assembly - Fiscal Session, 2026"), not extraordinary.
2. Undo snapshot. Every (row id, committee_id) of scheduled_meetings and
   committee_agendas goes into the new `committee_relink_undo` table before
   anything moves.
3. Relink. The target session is the latest AR session whose start_date is on
   or before the row's Central date (rows older than the earliest session take
   the earliest). The new committee row is the one with the same
   arkleg_committee_id in the target session, else in the latest earlier
   session that has one. Rows with no such row stay as they are. Committee
   rows are never deleted or edited: follows cascade on delete.

Undo: UPDATE each table's committee_id from committee_relink_undo (see
docs/plan.md, 2026-10-27 relink entry), after reverting the ingester change.

Revision ID: 20261027c_committee_relink
Revises: 20261027c_docket_key_balances
Create Date: 2026-10-27
"""
from __future__ import annotations

from datetime import date

import sqlalchemy as sa
from alembic import op

revision = "20261027c_committee_relink"
down_revision = "20261027c_docket_key_balances"
branch_labels = None
depends_on = None

_JOURNALS = "arkleg.state.ar.us Session Documents"

# (code, start, end, session_type, name, source)
SESSION_DATES = [
    (
        "2025R", "2025-01-13", "2025-05-05", "regular", "2025 Regular Session",
        f"{_JOURNALS}: start from '2025 Session Important Dates' (convening "
        "regular session: January 13, 2025); end from the 2025R House Journal "
        "(Sine Die Adjournment of the Regular Session ... on May 5, 2025).",
    ),
    (
        "2026F", "2026-04-08", "2026-04-29", "fiscal", "2026 Fiscal Session",
        f"{_JOURNALS}: start from '2026 Fiscal Session Important Dates' "
        "(convening of fiscal session: Wednesday, April 8, 2026 at 12:00 "
        "noon); end from the 2026F House Journal (adjourned sine die in the "
        "Wednesday, April 29, 2026 entry).",
    ),
    (
        "2026S1", "2026-05-04", "2026-05-06", "extraordinary",
        "2026 First Extraordinary Session",
        f"{_JOURNALS}: start from the Governor's Call to Extraordinary Session "
        "(attested April 30, 2026; convene May 4, 2026 at 3:00 p.m.); end from "
        "the 2026S1 House Journal (adjourn sine die in the Wednesday, May 6, "
        "2026 entry).",
    ),
    (
        "2027R", "2027-01-11", None, "regular", "2027 Regular Session",
        f"{_JOURNALS}: start from '2027 Regular Session Important Dates' "
        "(convening regular session: January 11, 2027; Ark. Code 10-2-101(a), "
        "Ark. Const. art. 5, sec. 5). No source states an end date yet.",
    ),
]

# Shared by both tables: `t` is the row, `t.meeting_date` its timestamptz.
RELINK_TARGET_SQL = """
    SELECT t.id AS row_id, t.committee_id AS old_id, pick.id AS new_id
    FROM {table} t
    JOIN committees c1 ON c1.id = t.committee_id
    JOIN sessions s1 ON s1.id = c1.session_id AND s1.jurisdiction = 'AR'
    CROSS JOIN LATERAL (
        SELECT coalesce(
            (SELECT max(start_date) FROM sessions
             WHERE jurisdiction = 'AR' AND start_date IS NOT NULL
               AND start_date <= (t.meeting_date AT TIME ZONE 'America/Chicago')::date),
            (SELECT min(start_date) FROM sessions
             WHERE jurisdiction = 'AR' AND start_date IS NOT NULL)
        ) AS target_start
    ) tgt
    CROSS JOIN LATERAL (
        SELECT c2.id
        FROM committees c2
        JOIN sessions s2 ON s2.id = c2.session_id
        WHERE c2.arkleg_committee_id = c1.arkleg_committee_id
          AND s2.jurisdiction = 'AR'
          AND s2.start_date IS NOT NULL
          AND s2.start_date <= tgt.target_start
        ORDER BY s2.start_date DESC
        LIMIT 1
    ) pick
    WHERE c1.arkleg_committee_id IS NOT NULL
"""


def upgrade() -> None:
    op.execute("ALTER TABLE sessions ADD COLUMN dates_source TEXT")
    conn = op.get_bind()
    for code, start, end, stype, name, source in SESSION_DATES:
        conn.execute(
            sa.text(
                "UPDATE sessions SET start_date = :start, "
                "end_date = :end, session_type = :stype, name = :name, "
                "dates_source = :source, updated_at = now() "
                "WHERE jurisdiction = 'AR' AND code = :code"
            ),
            {"start": date.fromisoformat(start),
             "end": date.fromisoformat(end) if end else None, "stype": stype, "name": name,
             "source": source, "code": code},
        )

    op.execute(
        """
        CREATE TABLE committee_relink_undo (
            id BIGSERIAL PRIMARY KEY,
            table_name VARCHAR(32) NOT NULL,
            row_id UUID NOT NULL,
            committee_id UUID,
            captured_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_committee_relink_undo_row "
        "ON committee_relink_undo (table_name, row_id)"
    )
    for table in ("scheduled_meetings", "committee_agendas"):
        op.execute(
            f"INSERT INTO committee_relink_undo (table_name, row_id, committee_id) "
            f"SELECT '{table}', id, committee_id FROM {table}"
        )
        op.execute(
            f"""
            UPDATE {table} t SET committee_id = m.new_id
            FROM ({RELINK_TARGET_SQL.format(table=table)}) m
            WHERE t.id = m.row_id AND m.new_id <> m.old_id
            """
        )


def downgrade() -> None:
    for table in ("scheduled_meetings", "committee_agendas"):
        op.execute(
            f"""
            UPDATE {table} t SET committee_id = u.committee_id
            FROM committee_relink_undo u
            WHERE u.table_name = '{table}' AND u.row_id = t.id
              AND t.committee_id IS DISTINCT FROM u.committee_id
            """
        )
    op.execute("DROP TABLE IF EXISTS committee_relink_undo")
    op.execute("ALTER TABLE sessions DROP COLUMN IF EXISTS dates_source")
