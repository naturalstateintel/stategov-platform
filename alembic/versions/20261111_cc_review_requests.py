"""Bill review requests: send a bill to anyone, they comment without an account.

A signed-in reader sends one bill (one version of it) to one or more people by
email address. Each recipient gets their own row with an unguessable token; the
link carrying that token opens a public page that shows the bill and takes
comments without a login. Comments come back to the sender through
GET /api/me/reviews.

Three new tables, nothing existing is altered:

- review_requests    one send: who sent it (user + tenant key), which bill and
                     version, the optional note and question.
- review_recipients  one row per recipient: token, address, optional name,
                     status (active | revoked), expiry, email bookkeeping.
- review_comments    what a recipient wrote, on the whole bill or anchored to a
                     printed page and line or to a section.

None of this is a legislative fact. The sender's account deletion cascades
through users.id.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261111_cc_review_requests"
down_revision = "20261111_cc_calendar_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "review_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "sender_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sender_tenant_key", sa.Text(), nullable=False),
        # The name shown to recipients, captured at send time.
        sa.Column("sender_name", sa.Text(), nullable=False),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # The version the reviewer reads (LegiScan doc_id) and its label, as
        # sent. Null when the bill had no version on record at send time.
        sa.Column("doc_id", sa.BigInteger(), nullable=True),
        sa.Column("version_label", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("question", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    op.create_index(
        "ix_review_requests_sender_created",
        "review_requests",
        ["sender_user_id", sa.text("created_at DESC")],
    )

    op.create_table(
        "review_recipients",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("review_requests.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("token", sa.Text(), nullable=False, unique=True),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default="active"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        # First time the review page loaded the link (the API call the page makes).
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        # When the invitation email was accepted by the mail service. Null when
        # email is off or the send failed: the sender copies the link instead.
        sa.Column("emailed_at", sa.DateTime(timezone=True), nullable=True),
        # Last time the sender was emailed about this recipient's comments
        # (throttles reply mail to one per window).
        sa.Column("sender_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.CheckConstraint("status IN ('active', 'revoked')", name="ck_review_recipients_status"),
    )

    op.create_table(
        "review_comments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("review_requests.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "recipient_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("review_recipients.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        # 'bill' (the whole bill), 'line' (printed page + line) or 'section'.
        sa.Column("anchor_kind", sa.Text(), nullable=False, server_default="bill"),
        sa.Column("anchor_page", sa.Integer(), nullable=True),
        sa.Column("anchor_line", sa.Integer(), nullable=True),
        sa.Column("anchor_section", sa.Text(), nullable=True),
        # The line or section heading as the server read it from the bill text.
        sa.Column("quote", sa.Text(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("reviewer_name", sa.Text(), nullable=True),
        # Sender has seen it in the app.
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.CheckConstraint(
            "anchor_kind IN ('bill', 'line', 'section')", name="ck_review_comments_anchor"
        ),
    )


def downgrade() -> None:
    op.drop_table("review_comments")
    op.drop_table("review_recipients")
    op.drop_index("ix_review_requests_sender_created", table_name="review_requests")
    op.drop_table("review_requests")
