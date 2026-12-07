"""An organization's Constant Contact connection, and the drafts made from reports.

- org_constant_contact          one row per organization: the OAuth tokens,
                                encrypted (AES-256-GCM, CONSTANT_CONTACT_TOKEN_KEY,
                                the owner key as associated data), their expiry,
                                and who connected it.
- org_constant_contact_drafts   one row per draft campaign made from a report:
                                which report and revision, the campaign ids, who
                                and when. So a second click can show the draft
                                that already exists instead of making another.

Nothing existing is altered. `organization.deleted` purges both
(account_purge._purge_owner; drafts also go with their report).
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261113b_org_constant_contact"
down_revision = "20261118_org_restricted_users"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "org_constant_contact",
        sa.Column("tenant_key", sa.Text(), primary_key=True),
        sa.Column("access_token_enc", sa.LargeBinary(), nullable=False),
        sa.Column("refresh_token_enc", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("connected_by", sa.Text(), nullable=False),
        sa.Column(
            "connected_at",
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
        sa.CheckConstraint("tenant_key LIKE 'org:%'", name="ck_org_constant_contact_org"),
    )
    op.create_table(
        "org_constant_contact_drafts",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column(
            "report_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_reports.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("campaign_id", sa.Text(), nullable=False),
        sa.Column("activity_id", sa.Text(), nullable=False),
        sa.Column("campaign_name", sa.Text(), nullable=False),
        sa.Column("made_by", sa.Text(), nullable=False),
        sa.Column("made_by_name", sa.Text(), nullable=True),
        sa.Column(
            "made_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )


def downgrade() -> None:
    op.drop_table("org_constant_contact_drafts")
    op.drop_table("org_constant_contact")
