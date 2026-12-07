"""Selections captured at signup, and the storage exclusions never had.

Two columns, for two halves of the same story: the alert picker on stategov.io
asks a visitor what to watch and how loud each row should be, and until now the
signup endpoint could accept none of it.

`email_subscribers.pending_preferences`
---------------------------------------
What a brand-new address asked for, held until the confirmation link is
clicked, and applied only then.

Held rather than applied because anyone can type anyone's address into a public
form. If a signup payload were applied on arrival, a stranger could point an
existing subscriber at committees they do not care about or turn their alerts
off, and the subscriber would find out by not being told about a hearing. The
click on the confirmation link is the only proof the person owns the mailbox,
so it is the only moment the payload may take effect.

It is also why this is a staging column and not a second copy of the
preferences. Exactly one storage model stays canonical (`event_cadences` plus
the watch rows in `tenant_watch_subscriptions`); this column is written once at
signup, read once at confirmation, and set back to NULL. A row with a non-NULL
value is a subscription that has not been confirmed yet, and nothing else reads
it.

The creation path only ever writes it for an address with no row at all, so an
existing subscriber's pending payload cannot be overwritten by a third party
either.

`tenant_watch_subscriptions.exclude_terms`
------------------------------------------
"Don't tell me about", the negative half of a topic watch, which had no
storage anywhere. It sits on the same row as `topic_terms`, mirroring it
exactly: one row per subscriber, terms lowercased, matched by `position()`
against the same lowercased title + subtitle the positive terms are matched
against.

On the same row rather than in `tenant_watch_settings` (which is where the API
contract first proposed it) for a load-bearing reason: an email-only subscriber
deliberately never has a `tenant_watch_settings` row, and that absence is what
keeps the two existing recipient passes from seeing subscriber events at all.
Both of those passes INNER JOIN that table. Giving subscribers a row there to
hold exclusions would have handed them to the tenant fan-out and mailed every
subscriber twice.

Nullable, so every existing row (app tenants included) keeps meaning exactly
what it means today: no exclusions, nothing filtered.

Revision ID: 0045_signup_selections
Revises: 0044_users_event_cadences
Create Date: 2026-08-05
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0045_signup_selections"
down_revision = "0044_users_event_cadences"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "email_subscribers",
        sa.Column("pending_preferences", JSONB(), nullable=True),
    )
    # NULL is the normal state (nothing pending). When it is set it must be an
    # object, because the applier reads named keys out of it and a stored array
    # or scalar would blow up at confirmation time, i.e. on the one click that
    # must never fail.
    op.create_check_constraint(
        "ck_email_subscribers_pending_object",
        "email_subscribers",
        "pending_preferences IS NULL OR jsonb_typeof(pending_preferences) = 'object'",
    )

    op.add_column(
        "tenant_watch_subscriptions",
        sa.Column("exclude_terms", JSONB(), nullable=True),
    )
    # Same shape as topic_terms: an array of strings or nothing. The emitter
    # unrolls it with jsonb_array_elements_text, which errors on a non-array,
    # and that would take down the whole topic pass for every tenant.
    op.create_check_constraint(
        "ck_tws_exclude_terms_array",
        "tenant_watch_subscriptions",
        "exclude_terms IS NULL OR jsonb_typeof(exclude_terms) = 'array'",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_tws_exclude_terms_array", "tenant_watch_subscriptions", type_="check"
    )
    op.drop_column("tenant_watch_subscriptions", "exclude_terms")
    op.drop_constraint(
        "ck_email_subscribers_pending_object", "email_subscribers", type_="check"
    )
    op.drop_column("email_subscribers", "pending_preferences")
