"""Address-keyed email suppression list (CAN-SPAM unsubscribe).

Keyed on the lowercased EMAIL ADDRESS, deliberately not on `users.id`.

Two populations receive our mail today and only one of them has a user row.
Literal `tenant_watch_settings.notify_emails` entries are raw strings that the
notifier resolves at send time (`_resolve_tenant_recipients`); there is no row
anywhere to hang an `email_enabled` flag on. CAN-SPAM does not care that we
never made those people an account, so the suppression record has to be keyed
on the only identifier every recipient actually has.

That choice also carries story 3.5 (email-only subscribers): a recipient with
no app account slots into this table, and into the signed link tokens, without
a schema change.

`users.email_enabled` stays the user-facing preference and is mirrored whenever
an address that maps to a user is suppressed or resubscribed, so the existing
send gates and `GET /api/me/preferences` never disagree with what actually
happens.

Revision ID: 0042_email_suppressions
Revises: 0041_digest_drain_bookkeeping
Create Date: 2026-08-05
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0042_email_suppressions"
down_revision = "0041_digest_drain_bookkeeping"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_suppressions",
        # The address IS the key. Stored lowercased and trimmed by the writer;
        # every send-time lookup compares against lower(...) so a row written
        # any other way still matches.
        sa.Column("email", sa.String(length=256), primary_key=True),
        sa.Column(
            "suppressed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        # Where the unsubscribe came from: 'one_click' (RFC 8058 header POST),
        # 'link' (the confirm page), 'preferences' (the prefs page button).
        # Kept for support questions ("I never unsubscribed"), never for
        # gating - a row here suppresses regardless of source.
        sa.Column(
            "source",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'link'"),
        ),
    )
    # The primary key already indexes `email`, but every send-time predicate
    # compares lower(email), so a functional index is what actually gets used
    # once the list is large enough for the planner to care.
    op.create_index(
        "ix_email_suppressions_email_lower",
        "email_suppressions",
        [sa.text("lower(email)")],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_email_suppressions_email_lower", table_name="email_suppressions")
    op.drop_table("email_suppressions")
