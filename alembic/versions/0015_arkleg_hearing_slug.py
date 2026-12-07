"""arkleg_hearing_slug — deterministic join key on scheduled_meetings

Step (c) of the media↔platform hearing join (C+aliases). See
`docs/media-platform-join-design.md`.

Adds `arkleg_hearing_slug TEXT NULL` to `scheduled_meetings` with a
partial index for non-null values. Backfills existing rows in the
same migration via a SQL slugify that mirrors the Python implementation
in `workers/hearing_slug.py`:

    YYYY-MM-DD-<slugified-canonical-name>

where the date is `meeting_date AT TIME ZONE 'America/Chicago'` and
the slug strips non-alphanumeric runs to single hyphens.

Rows without a `committee_id` (the unresolved cohort) get NULL.

Revision ID: 0015_arkleg_hearing_slug
Revises: 0014_committee_aliases
Create Date: 2026-05-20

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0015_arkleg_hearing_slug"
down_revision: str | None = "0014_committee_aliases"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "scheduled_meetings",
        sa.Column("arkleg_hearing_slug", sa.Text(), nullable=True),
    )

    # Backfill from committees.name. Pins the SQL slugify to mirror
    # `workers/hearing_slug.py::slugify_committee_name`. A test asserts
    # the two stay in lockstep — see tests/test_hearing_slug.py.
    op.execute(
        sa.text(
            """
            UPDATE scheduled_meetings sm
               SET arkleg_hearing_slug =
                   to_char(sm.meeting_date AT TIME ZONE 'America/Chicago',
                           'YYYY-MM-DD')
                   || '-'
                   || trim(both '-' from regexp_replace(
                          lower(c.name), '[^a-z0-9]+', '-', 'g'
                      ))
              FROM committees c
             WHERE sm.committee_id = c.id
            """
        )
    )

    op.create_index(
        "ix_scheduled_meetings_arkleg_hearing_slug",
        "scheduled_meetings",
        ["arkleg_hearing_slug"],
        postgresql_where=sa.text("arkleg_hearing_slug IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_scheduled_meetings_arkleg_hearing_slug",
        table_name="scheduled_meetings",
    )
    op.drop_column("scheduled_meetings", "arkleg_hearing_slug")
