"""Org review desk: a committee reviews each week's bills and refers them to sections.

Moves the review desk off the earlier app's private bucket (one JSON object per
organization) into four tables, every row owned by one Clerk organization:

- org_review_desks        one row per organization: the session it reviews, the
                          bill types, who reads which bill numbers (ten lanes,
                          one per last digit) and the section list.
- org_review_bills        the organization's decisions on one bill: its adopted
                          position and its referral to sections.
- org_review_entries      one member's own review of one bill. One row per
                          (organization, bill, member), so eleven reviewers
                          saving at once never overwrite each other.
- org_review_annotations  a member's highlight on one version of a bill's text.

Bills are keyed "<session>:<bill>" ("2027R:HB1001"), so a bill with the same
number in another session is a different review. None of this is a
legislative fact, and nothing existing is altered.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261113_org_review_desk"
down_revision = "20261113_org_mail_sends"
branch_labels = None
depends_on = None


def _stamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "org_review_desks",
        sa.Column("org_id", sa.Text(), primary_key=True),
        sa.Column("session_code", sa.Text(), nullable=False),
        sa.Column("bill_types", postgresql.JSONB(), nullable=False),
        # Ten {digit, reviewer: {userId?, label}} objects, in digit order.
        sa.Column("lanes", postgresql.JSONB(), nullable=False),
        # [{id, name}]; null until an admin saves the list.
        sa.Column("sections", postgresql.JSONB(), nullable=True),
        *_stamps(),
    )

    op.create_table(
        "org_review_bills",
        sa.Column("org_id", sa.Text(), nullable=False),
        sa.Column("bill_key", sa.Text(), nullable=False),
        # {position, basis, by: {userId, name}, at}
        sa.Column("position", postgresql.JSONB(), nullable=True),
        # {sections, kind?, respondBy, by: {userId, name}, at}
        sa.Column("referral", postgresql.JSONB(), nullable=True),
        *_stamps(),
        sa.PrimaryKeyConstraint("org_id", "bill_key", name="pk_org_review_bills"),
    )

    op.create_table(
        "org_review_entries",
        sa.Column("org_id", sa.Text(), nullable=False),
        sa.Column("bill_key", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("by_name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="unread"),
        sa.Column("recommendation", sa.Text(), nullable=False, server_default="none"),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("sections", postgresql.JSONB(), nullable=True),
        sa.Column("refer_kind", sa.Text(), nullable=True),
        sa.Column("seen_action_at", sa.Text(), nullable=True),
        *_stamps(),
        sa.PrimaryKeyConstraint("org_id", "bill_key", "user_id", name="pk_org_review_entries"),
        sa.CheckConstraint(
            "status IN ('unread', 'screened', 'reviewed', 'needs_discussion')",
            name="ck_org_review_entries_status",
        ),
        sa.CheckConstraint(
            "recommendation IN ('none', 'support', 'oppose', 'neutral', 'refer', 'monitor', 'amend')",
            name="ck_org_review_entries_recommendation",
        ),
        sa.CheckConstraint(
            "refer_kind IS NULL OR refer_kind IN ('comment', 'information')",
            name="ck_org_review_entries_refer_kind",
        ),
    )

    op.create_table(
        "org_review_annotations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", sa.Text(), nullable=False),
        sa.Column("bill_key", sa.Text(), nullable=False),
        sa.Column("doc_id", sa.BigInteger(), nullable=False),
        sa.Column("start_block", sa.Integer(), nullable=False),
        sa.Column("start_offset", sa.Integer(), nullable=False),
        sa.Column("end_block", sa.Integer(), nullable=False),
        sa.Column("end_offset", sa.Integer(), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False, server_default=""),
        sa.Column("comment", sa.Text(), nullable=False, server_default=""),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("by_name", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    op.create_index(
        "ix_org_review_annotations_org_bill", "org_review_annotations", ["org_id", "bill_key"]
    )


def downgrade() -> None:
    op.drop_index("ix_org_review_annotations_org_bill", table_name="org_review_annotations")
    op.drop_table("org_review_annotations")
    op.drop_table("org_review_entries")
    op.drop_table("org_review_bills")
    op.drop_table("org_review_desks")
