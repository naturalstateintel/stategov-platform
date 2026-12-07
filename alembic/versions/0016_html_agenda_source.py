"""html_agenda_source — track agenda source + PDF URL on meetings

Adds two pieces of plumbing for the HTML-scraped agenda ingestion path
(complementing the existing FTP-fed `CommitteeAgendas.txt` path):

* `committee_agendas.source` — distinguishes `ftp` (authoritative when
  present) from `html_pdf` (gap-fill scraped from arkleg.state.ar.us
  calendar). Required so the FTP ingester's DELETE+INSERT pattern can
  safely refresh its own rows without nuking the HTML-scraped ones.
* `scheduled_meetings.agenda_pdf_url` — the agenda PDF link discovered
  on the calendar HTML for this meeting (NULL = none published or not
  yet scraped).
* `scheduled_meetings.agenda_pdf_fetched_at` — last successful PDF
  fetch + parse. Used by the daily re-poll cadence to skip meetings
  we've already processed today.

Revision ID: 0016_html_agenda_source
Revises: 0015_arkleg_hearing_slug
Create Date: 2026-05-20

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0016_html_agenda_source"
down_revision: str | None = "0015_arkleg_hearing_slug"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "committee_agendas",
        sa.Column(
            "source",
            sa.String(16),
            nullable=False,
            server_default="ftp",
        ),
    )
    op.create_index(
        "ix_committee_agendas_source",
        "committee_agendas",
        ["source"],
    )

    op.add_column(
        "scheduled_meetings",
        sa.Column("agenda_pdf_url", sa.Text(), nullable=True),
    )
    op.add_column(
        "scheduled_meetings",
        sa.Column(
            "agenda_pdf_fetched_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("scheduled_meetings", "agenda_pdf_fetched_at")
    op.drop_column("scheduled_meetings", "agenda_pdf_url")
    op.drop_index(
        "ix_committee_agendas_source", table_name="committee_agendas"
    )
    op.drop_column("committee_agendas", "source")
