"""Track lifecycle claims, onboarding email preferences, and legislators' Clips views."""

import sqlalchemy as sa

from alembic import op

revision = "20261202_onboarding_lifecycle"
down_revision = "20261202_org_ai_controls"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "onboarding_orgs",
        sa.Column("checkin_due", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("onboarding_sends", sa.Column("attempted_at", sa.DateTime(timezone=True)))
    # Legacy pending welcomes have unknown delivery status and provider key age.
    op.execute("UPDATE onboarding_sends SET attempted_at = 'epoch' WHERE sent_at IS NULL")
    op.create_table("onboarding_opt_outs", sa.Column("email", sa.Text(), primary_key=True))
    op.create_table(
        "clip_views",
        sa.Column("tenant_key", sa.Text(), primary_key=True),
        sa.Column("clerk_user_id", sa.Text(), primary_key=True),
        sa.Column("moment_id", sa.Text(), primary_key=True),
        sa.Column(
            "viewed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade():
    op.drop_table("clip_views")
    op.drop_table("onboarding_opt_outs")
    op.drop_column("onboarding_sends", "attempted_at")
    op.drop_column("onboarding_orgs", "checkin_due")
