"""Client onboarding: one row per customer organization and a log of every email sent.

Part 1 of docs/specs/client-onboarding.md (stategov-one). Two new tables,
nothing existing is altered:

- onboarding_orgs    one row per customer organization, written when it is
                     provisioned (scripts/provision_org.py): its type, contract
                     dates, first admin, onboarding stage and a pause switch.
- onboarding_sends   every onboarding or nurture email sent, one row per
                     organization, email and recipient. The row is written
                     before the send (sent_at NULL) and stamped after it, so a
                     crash between the two is retried with the same Resend
                     idempotency key instead of sending twice.

`organization.deleted` purges both (account_purge._purge_owner).
"""

import sqlalchemy as sa

from alembic import op

revision = "20261116_onboarding"
down_revision = "20261116_cal_oauth"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "onboarding_orgs",
        sa.Column("tenant_key", sa.Text(), primary_key=True),
        sa.Column("org_type", sa.Text(), nullable=False),
        # Contract date and renewal or end-of-term date.
        sa.Column("signed_on", sa.Date(), nullable=False),
        sa.Column("renews_on", sa.Date(), nullable=False),
        # The first admin, who gets the welcome email.
        sa.Column("primary_contact_email", sa.Text(), nullable=False),
        sa.Column("primary_contact_name", sa.Text(), nullable=True),
        # Day 0: when the welcome email was sent. NULL until it is.
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        # True stops every onboarding and nurture email to this organization.
        sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("stage", sa.Text(), nullable=False, server_default="onboarding"),
        sa.CheckConstraint("tenant_key LIKE 'org:%'", name="ck_onboarding_orgs_org"),
        sa.CheckConstraint(
            "org_type IN ('lobbying_firm', 'in_house', 'legislator_office', 'association')",
            name="ck_onboarding_orgs_type",
        ),
        sa.CheckConstraint(
            "stage IN ('onboarding', 'nurture', 'ended')", name="ck_onboarding_orgs_stage"
        ),
    )

    op.create_table(
        "onboarding_sends",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        # Which email: "welcome", "day2_invite", ... One file per email.
        sa.Column("email_key", sa.Text(), nullable=False),
        sa.Column("recipient", sa.Text(), nullable=False),
        # NULL = claimed but not confirmed sent (a crash or a Resend failure).
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resend_id", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("tenant_key", "email_key", "recipient"),
        sa.CheckConstraint("tenant_key LIKE 'org:%'", name="ck_onboarding_sends_org"),
    )


def downgrade() -> None:
    op.drop_table("onboarding_sends")
    op.drop_table("onboarding_orgs")
