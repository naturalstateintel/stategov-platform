"""Email-only subscribers: an address that receives alerts with no account.

FR73. Today every recipient is either a `users` row (Clerk-backed) or a literal
string in `tenant_watch_settings.notify_emails`. Neither fits a stranger who
signs up on the marketing site with only an email address, so this adds a third
one.

Why a new table instead of a `users` row
----------------------------------------
A `users` row carries `clerk_user_id NOT NULL UNIQUE` and exists to be the
substrate's mirror of a Clerk account. Minting a synthetic Clerk id for someone
who has no Clerk account puts a permanent lie in the column every auth path
reads, and the first time a real account is created for that address the two
rows have to be reconciled by hand. So the subscriber gets its own table, and
`users` keeps meaning exactly what it means today.

Why the targeting still lives in `tenant_watch_subscriptions`
-------------------------------------------------------------
That table IS the alert engine's targeting spine (decision D13), and
`tenant_key` is opaque TEXT, deliberately not a FK. Eleven emitters in
`workers/alert_events.py` already fan out over it. Giving each subscriber its
own reserved key (`sub:<uuid>`, stored on the row so the join is on an indexed
equality) means every existing emitter targets a subscriber with no change at
all, and the notifier is the only place that had to learn a third recipient
source.

The two existing recipient paths are untouched by construction: both of them
INNER JOIN `tenant_watch_settings`, and a subscriber never gets a row there.
A subscriber's tenant key is therefore invisible to them.

Cadence is a MAP from day one
-----------------------------
`users.email_cadence` is a scalar plus a flat `email_event_types` allowlist.
Tal decided cadence is chosen per alert type (D17), so the next story converts
that pair into a map. A brand-new table should not ship with the shape we
already know is being replaced, so `event_cadences` is `{event_type: cadence}`
here, where the cadence may also be `off`. That folds the opt-in list and the
cadence into one field: `off` IS the opt-out, so there is no second column that
can disagree with the first.

A missing key reads as `off`. An address that never chose a type receives
nothing, which is the only safe default for a recipient we mailed on the
strength of a web form.

`last_digest_at` is a map for the same reason: with cadence per type, a
subscriber can be mid-window on `daily` and mid-window on `weekly` at the same
moment, so one scalar clock cannot say when either bucket was last drained.

Unsubscribe and confirmation
----------------------------
There is deliberately no `unsubscribed` column. `email_suppressions` (0042) is
address-keyed precisely so it covers recipients with no row of their own, and
it is enforced at send time by every pass. A second flag here would be a second
source of truth for the same question.

`confirmed_at` is the opposite case and does need to be here: it is a fact
about this subscription, not about the address, and an unconfirmed address must
never receive mail. Anyone can type anyone's address into a public form.

Revision ID: 0043_email_subscribers
Revises: 0042_email_suppressions
Create Date: 2026-08-05
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0043_email_subscribers"
down_revision = "0042_email_suppressions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_subscribers",
        sa.Column(
            "id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        # Stored lowercased and trimmed by the writer, exactly like
        # email_suppressions.email, so the signed-token subject, the
        # suppression key and every send-time comparison are the same string.
        sa.Column("email", sa.String(length=256), nullable=False),
        # The reserved `tenant_watch_subscriptions.tenant_key` this subscriber
        # owns: 'sub:<id>'. Stored rather than derived so the notifier's join
        # is an indexed equality instead of a computed expression, and so the
        # reservation is visible in the data rather than only in code.
        sa.Column("tenant_key", sa.Text(), nullable=False),
        # NULL until the address proves it wants this. No confirmation, no
        # mail — enforced at SEND time in the notifier, never at signup time,
        # matching how every other opt-in gate in this system works.
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        # When the last confirmation email went out. Throttles re-sends so the
        # public signup route cannot be used to mail-bomb an address.
        sa.Column("confirmation_sent_at", sa.DateTime(timezone=True), nullable=True),
        # {event_type: 'off' | 'immediate' | 'daily' | 'weekly'}. A missing key
        # reads as 'off'. Default '{}' means a row inserted with no explicit
        # preferences receives nothing rather than everything.
        sa.Column(
            "event_cadences",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        # {cadence: iso8601 timestamp} — when this subscriber's `daily` and
        # `weekly` buckets were last drained. Bookkeeping only: it answers
        # *when* they were last mailed, never *whether* a row was delivered.
        # alert_events.dispatched_at remains the sole delivery record.
        sa.Column(
            "last_digest_at",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(event_cadences) = 'object'",
            name="ck_email_subscribers_cadences_object",
        ),
        # Every VALUE must be one of the four cadences. Without this a typo in
        # a writer ('Daily') would read as an unknown cadence, which the SQL
        # CASE branches evaluate as 0 hours = always due, silently converting
        # a weekly subscriber to per-poll mail. jsonpath rather than a
        # subquery because CHECK constraints cannot contain one; the
        # `.type() != "string"` arm catches a non-string value, which a bare
        # `!=` comparison against a string would leave as unknown and admit.
        sa.CheckConstraint(
            "NOT jsonb_path_exists(event_cadences, "
            "'$.* ? (@.type() != \"string\" || (@ != \"off\" && "
            '@ != "immediate" && @ != "daily" && @ != "weekly"))\')',
            name="ck_email_subscribers_cadence_values",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(last_digest_at) = 'object'",
            name="ck_email_subscribers_last_digest_object",
        ),
        # The reservation, enforced by the database rather than by convention:
        # a subscriber key can never collide with an app tenant key, and two
        # subscribers can never share one.
        sa.CheckConstraint(
            "tenant_key LIKE 'sub:%'",
            name="ck_email_subscribers_tenant_key_prefix",
        ),
    )
    # One subscriber per address. Functional + unique for the same reason
    # email_suppressions has one: every lookup compares lower(email), and two
    # rows differing only in case would silently split one person's
    # preferences in two.
    op.create_index(
        "ix_email_subscribers_email_lower",
        "email_subscribers",
        [sa.text("lower(email)")],
        unique=True,
    )
    # The notifier's third recipient source joins alert_events.tenant_key to
    # this column on every poll.
    op.create_index(
        "ix_email_subscribers_tenant_key",
        "email_subscribers",
        ["tenant_key"],
        unique=True,
    )


def downgrade() -> None:
    # The watch rows are keyed by the opaque `tenant_key`, so nothing in the
    # database would clean them up on its own. Left behind they would target
    # emitters at a subscriber that no longer exists, filling the outbox with
    # rows no pass can ever send.
    op.execute("DELETE FROM tenant_watch_subscriptions WHERE tenant_key LIKE 'sub:%'")
    op.drop_index("ix_email_subscribers_tenant_key", table_name="email_subscribers")
    op.drop_index("ix_email_subscribers_email_lower", table_name="email_subscribers")
    op.drop_table("email_subscribers")
