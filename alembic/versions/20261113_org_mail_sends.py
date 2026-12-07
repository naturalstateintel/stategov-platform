"""Organization mail send log (legtrack_platform/org_mail).

One row per message StateGov sends, or would have sent, on an
organization's behalf: amendment alerts, daily digests, expert-feedback
requests and nudges, and scheduled weekly reports.

- dedupe_key is unique. A message is claimed by inserting its row before any
  send, so a second run (or a second worker) can never send it again. Only a
  failed row is retried, at most three times.
- items lists what the message carried (amendment ids for an alert), so a
  later alert never repeats an amendment one recipient already had.
- status: pending | sent | dry_run | killed | held | suppressed | failed.
- owner_key is the follows owner the message came from (user:<clerk id> or
  org:<clerk org id>); org_id is the Clerk organization it was sent for, which
  is what an organization admin's Settings log filters on.

Only new tables; nothing existing is altered.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261113_org_mail_sends"
down_revision = "20261116_onboarding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "org_mail_sends",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("dedupe_key", sa.Text(), nullable=False, unique=True),
        sa.Column("owner_key", sa.Text(), nullable=True),
        sa.Column("org_id", sa.Text(), nullable=True),
        sa.Column("to_email", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "items", postgresql.ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column(
            "meta", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("provider_id", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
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
            "status IN ('pending','sent','dry_run','killed','held','suppressed','failed')",
            name="ck_org_mail_sends_status",
        ),
    )
    op.create_index("ix_org_mail_sends_org", "org_mail_sends", ["org_id", "created_at"])
    op.create_index("ix_org_mail_sends_owner", "org_mail_sends", ["owner_key", "created_at"])
    op.create_index("ix_org_mail_sends_to_kind", "org_mail_sends", ["to_email", "kind"])


def downgrade() -> None:
    op.drop_index("ix_org_mail_sends_to_kind", table_name="org_mail_sends")
    op.drop_index("ix_org_mail_sends_owner", table_name="org_mail_sends")
    op.drop_index("ix_org_mail_sends_org", table_name="org_mail_sends")
    op.drop_table("org_mail_sends")
