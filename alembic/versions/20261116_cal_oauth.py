"""The reader's calendar connected by OAuth (Microsoft or Google).

user_calendar_oauth: one row per account. The refresh token and the cached
access token are Fernet ciphertext under CALENDAR_TOKEN_KEY; neither is ever
stored in the clear. A reader has one external calendar, so the API clears
user_calendar_links.external_url when this row is written and deletes this row
when a pasted link is saved.

calendar_oauth_tickets: a finished provider sign-in parked until the app
completes it with the session that started it. Single use, minutes long; only
digests of the ticket and the flow ID are kept, and the tokens are Fernet
ciphertext.

Additive only: two new tables.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261116_cal_oauth"
down_revision = "20261113_org_client_reports"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_calendar_oauth",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("account_email", sa.Text(), nullable=True),
        sa.Column("refresh_token_enc", sa.Text(), nullable=False),
        sa.Column("access_token_enc", sa.Text(), nullable=True),
        sa.Column("access_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_error", sa.String(64), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.CheckConstraint(
            "provider IN ('outlook', 'google')", name="ck_user_calendar_oauth_provider"
        ),
    )
    op.create_table(
        "calendar_oauth_tickets",
        sa.Column("ticket_hash", sa.String(64), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("flow_hash", sa.String(64), nullable=False),
        sa.Column("tokens_enc", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    op.create_index(
        "ix_calendar_oauth_tickets_user_id", "calendar_oauth_tickets", ["user_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_calendar_oauth_tickets_user_id", table_name="calendar_oauth_tickets")
    op.drop_table("calendar_oauth_tickets")
    op.drop_table("user_calendar_oauth")
