"""Organization restricted users: people walled off from one organization.

A row keeps one person out of one organization's shared workspace, even if
that person becomes a member of the organization in Clerk. It is the
platform's copy of a contractual firewall that whip-api keeps in
`whip_restricted_users`. auth.get_clerk_claims drops the organization from a
restricted caller's session, so every route that reads the organization from
the session sees a personal workspace instead.

A row names the person by Clerk user id, by email, or both. Rows are added by
hand; nothing in the API writes them. Clerk ids here are rewritten with every
other stored id when StateGov moves Clerk instances (stategov-one
scripts/clerk/remap-ids.py).

Only a new table; nothing existing is altered.
"""

import sqlalchemy as sa

from alembic import op

revision = "20261118_org_restricted_users"
down_revision = "20261116_review_token_hash"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "org_restricted_users",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("clerk_org_id", sa.Text(), nullable=False),
        sa.Column("clerk_user_id", sa.Text(), nullable=True),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.CheckConstraint(
            "clerk_user_id IS NOT NULL OR email IS NOT NULL", name="ck_org_restricted_users_who"
        ),
    )
    op.create_index("ix_org_restricted_users_org", "org_restricted_users", ["clerk_org_id"])


def downgrade() -> None:
    op.drop_index("ix_org_restricted_users_org", table_name="org_restricted_users")
    op.drop_table("org_restricted_users")
