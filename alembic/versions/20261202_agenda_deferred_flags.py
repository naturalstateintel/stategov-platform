"""Deferred-list flags on committee agenda items (B-07).

ArkLeg committee agenda PDFs end with a DEFERRED BILLS list of parked bills.
The extractor used to read every bill number in the PDF as a live agenda item,
so deferred bills fired hearing_scheduled and agenda_changed alerts.

`committee_agendas.is_deferred`: the item sits under the PDF's deferred
heading. `committee_agendas.pulled_from_deferred`: the item was on this
meeting's deferred list and has moved back onto the live agenda. Both default
false, so every existing row stays an active item.

The upgrade also clears `agenda_pdf_content_hash` on upcoming meetings. The
ingester skips re-extraction when a PDF's bytes are unchanged, so without the
reset an agenda already parsed would keep its deferred bills marked active
until ArkLeg republished it. The next full poll re-parses those PDFs once.
The downgrade drops the two columns; the cleared hashes refill on that poll.
"""

import sqlalchemy as sa

from alembic import op

revision = "20261202_agenda_deferred_flags"
down_revision = "20261130_org_priority_digest"
branch_labels = None
depends_on = None


# committee_agendas is read by the live API. ADD COLUMN with a constant
# default is metadata-only, but still needs ACCESS EXCLUSIVE; behind a long
# read it would queue and block every later reader. Give up after a few
# seconds instead (the deploy fails and can be retried).
LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.execute(
        "ALTER TABLE committee_agendas "
        "ADD COLUMN IF NOT EXISTS is_deferred boolean NOT NULL DEFAULT false"
    )
    op.execute(
        "ALTER TABLE committee_agendas "
        "ADD COLUMN IF NOT EXISTS pulled_from_deferred boolean NOT NULL DEFAULT false"
    )
    op.execute(
        sa.text(
            "UPDATE scheduled_meetings SET agenda_pdf_content_hash = NULL "
            "WHERE agenda_pdf_content_hash IS NOT NULL AND meeting_date >= now()"
        )
    )


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.execute("ALTER TABLE committee_agendas DROP COLUMN IF EXISTS pulled_from_deferred")
    op.execute("ALTER TABLE committee_agendas DROP COLUMN IF EXISTS is_deferred")
