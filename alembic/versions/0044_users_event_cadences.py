"""Account holders get a per-event-type cadence map, like email subscribers.

Tal's decision D17d: cadence is chosen PER ALERT TYPE, so a person can say
"tell me the moment a hearing moves, put everything else in the daily roundup."

Today a `users` row carries two fields that together answer that question badly:

- `email_cadence` — ONE scalar for the whole account
- `email_event_types` — a flat JSONB allowlist, NULL meaning "every type"

Two fields for one question is two fields that can disagree. `email_subscribers`
(0043) already ships the answer: `event_cadences`, a `{event_type: off |
immediate | daily | weekly}` map where a missing key reads as `off` and `off`
IS the opt-out, so there is no second allowlist to contradict it. This migration
gives `users` the same shape rather than leaving two recipient populations with
two cadence models, which would be a tax on every future story that touches
either.

Why a second new column (`email_digest_clocks`)
-----------------------------------------------
`email_last_digest_at` is one timestamp. With cadence per type, one person can
be mid-window on `daily` and mid-window on `weekly` at the same moment, and one
scalar clock cannot say when either bucket was last drained — draining the
daily bucket would reset the weekly window and silently suppress the weekly
roundup forever. So the clock becomes `{cadence: iso8601}`, exactly as
`email_subscribers.last_digest_at` already is.

Day-one behavior is unchanged, by construction
----------------------------------------------
Each existing row is backfilled to the map that means precisely what its scalar
cadence plus allowlist meant: its current cadence for every currently-enabled
type, and nothing (which reads as `off`) for the rest. `email_event_types IS
NULL` expands to all thirteen subscribable types, because NULL is exactly what
"all types" means today. An empty allowlist expands to `{}`, which is the same
all-off it already was. Nobody's mail changes volume, timing or content.

The clock backfill carries `email_last_digest_at` into the bucket named by the
user's current cadence, so a daily subscriber mid-window stays mid-window
instead of coming due the instant this deploys. An `immediate` user has no
bucket and gets `{}`; their clock was never read.

The server default is all-thirteen-at-`immediate` rather than `{}`
------------------------------------------------------------------
This is where `users` deliberately differs from `email_subscribers`, and it is
about defaults, not shape. A brand-new subscriber row defaults to `{}` because
nothing but a web form vouched for that address. A brand-new `users` row
defaults to today's meaning of its columns — `email_cadence = 'immediate'`,
`email_event_types = NULL`, i.e. every type immediately — because an account
already has a master switch in front of it (`email_enabled`, default OFF) and
nothing is mailed until a signed-in human turns it on. Defaulting to `{}` would
mean an account that flips `email_enabled` on receives silence, which is a
behavior change this migration has no business making.

One accepted consequence
------------------------
`email_event_types IS NULL` auto-enrolled a user in any event type added
LATER. An explicit map does not. That is the same trade `email_subscribers`
already made on purpose (a missing key reads as `off`, never as the default
map), and it is the safer direction: a new alert type turning itself on for
every existing account without anyone asking is the failure worth avoiding.
Nothing changes on day one; it only changes when a fourteenth type ships.

The old columns are NOT dropped
-------------------------------
`email_cadence`, `email_event_types` and `email_last_digest_at` stay exactly as
they are, and every read and write in the code moves to the new columns in the
same commit — nothing reads one while writing the other. Keeping them makes
`downgrade()` a true revert (drop the new columns and the old read path is
intact and still holds its pre-migration values) and gives a rollback window
against a live email system. They are dead storage from this commit onward and
a later cleanup migration drops them.

The one thing a downgrade does NOT restore: preference changes written after
this migration land only in the new columns, so rolling back reverts those
individual users to their pre-migration preferences. That is a genuine data
loss on rollback, bounded by how long the window stays open, and it is why the
window should be short.

Revision ID: 0044_users_event_cadences
Revises: 0043_email_subscribers
Create Date: 2026-08-05
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0044_users_event_cadences"
down_revision = "0043_email_subscribers"
branch_labels = None
depends_on = None


# Frozen copy of `notifier.SUBSCRIBABLE_EVENT_TYPES` as of this revision.
# Hardcoded on purpose: a migration must produce the same rows in five years'
# time as it did on the day it ran, and importing the live constant would make
# this backfill silently change meaning the next time an event type is added.
# A test asserts the code constant still matches, so the drift is loud.
_SUBSCRIBABLE_EVENT_TYPES = (
    "agenda_amendment",
    "agenda_changed",
    "agenda_published",
    "agenda_revised",
    "amendment_filed",
    "document_added",
    "document_removed",
    "document_revised",
    "hearing_scheduled",
    "recommended_for_study",
    "status_changed",
    "topic_match",
    "vote_recorded",
)

# Today's meaning of a fresh `users` row: `immediate`, every type. See the
# docstring for why this is not `{}`.
_DEFAULT_MAP_SQL = (
    "'{"
    + ", ".join(f'"{t}": "immediate"' for t in _SUBSCRIBABLE_EVENT_TYPES)
    + "}'::jsonb"
)


# The two backfill statements, at module scope so a test can run the REAL SQL
# against a seeded row rather than a re-implementation of it. A test that
# re-derives the rule proves the test agrees with itself; this one proves the
# migration does what the story promised.
#
# `jsonb_exists` rather than the `?` operator — `?` collides with driver
# parameter markers. `coalesce(..., '{}')` covers the empty-allowlist row,
# where an aggregate over zero rows returns NULL.
BACKFILL_CADENCES_SQL = """
    UPDATE users u
    SET email_event_cadences = (
        SELECT coalesce(jsonb_object_agg(t, u.email_cadence), '{}'::jsonb)
        FROM unnest(ARRAY[
            'agenda_amendment', 'agenda_changed', 'agenda_published',
            'agenda_revised', 'amendment_filed', 'document_added',
            'document_removed', 'document_revised', 'hearing_scheduled',
            'recommended_for_study', 'status_changed', 'topic_match',
            'vote_recorded'
        ]) AS t
        WHERE u.email_event_types IS NULL
           OR jsonb_exists(u.email_event_types, t)
    )
"""

# Carry the one timestamp into the bucket it belonged to, so a mid-window
# subscriber stays mid-window. An `immediate` user has no bucket and no clock
# that was ever read.
BACKFILL_CLOCKS_SQL = """
    UPDATE users
    SET email_digest_clocks = CASE
        WHEN email_last_digest_at IS NOT NULL
             AND email_cadence <> 'immediate'
        THEN jsonb_build_object(
                 email_cadence, to_jsonb(email_last_digest_at)
             )
        ELSE '{}'::jsonb
    END
"""


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "email_event_cadences",
            JSONB(),
            nullable=False,
            server_default=sa.text(_DEFAULT_MAP_SQL),
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "email_digest_clocks",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )

    # The map that means exactly what the old pair meant for THIS row, and the
    # clock carried into the bucket it belonged to.
    op.execute(BACKFILL_CADENCES_SQL)
    op.execute(BACKFILL_CLOCKS_SQL)

    op.create_check_constraint(
        "ck_users_event_cadences_object",
        "users",
        "jsonb_typeof(email_event_cadences) = 'object'",
    )
    # Every VALUE must be one of the four cadences — identical to
    # `ck_email_subscribers_cadence_values`. Without it a typo in a writer
    # ('Daily') reads as an unknown cadence, which `_due_interval_sql`
    # evaluates as 0 hours = always due, silently converting a weekly
    # subscriber to per-poll mail. jsonpath rather than a subquery because a
    # CHECK cannot contain one; the `.type() != "string"` arm catches a
    # non-string value that a bare `!=` against a string would leave unknown
    # and therefore admit.
    op.create_check_constraint(
        "ck_users_event_cadences_values",
        "users",
        "NOT jsonb_path_exists(email_event_cadences, "
        "'$.* ? (@.type() != \"string\" || (@ != \"off\" && "
        '@ != "immediate" && @ != "daily" && @ != "weekly"))\')',
    )
    op.create_check_constraint(
        "ck_users_digest_clocks_object",
        "users",
        "jsonb_typeof(email_digest_clocks) = 'object'",
    )


def downgrade() -> None:
    # A true revert: the old columns were never touched by upgrade(), so
    # dropping these two leaves every pre-migration value exactly where the
    # old read path expects it. See the docstring for the one thing this does
    # not restore (preference edits made while the new columns were live).
    op.drop_constraint("ck_users_digest_clocks_object", "users", type_="check")
    op.drop_constraint("ck_users_event_cadences_values", "users", type_="check")
    op.drop_constraint("ck_users_event_cadences_object", "users", type_="check")
    op.drop_column("users", "email_digest_clocks")
    op.drop_column("users", "email_event_cadences")
