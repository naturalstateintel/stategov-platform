"""Store first-touch user attribution, welcome first name, and idempotent join notices."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261223_user_attr_welcome"
down_revision = "20261222_welcome_claim"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.add_column(
        "self_serve_onboarding_enrollments",
        sa.Column("recipient_first_name", sa.Text(), nullable=True),
    )
    op.create_table(
        "user_attributions",
        sa.Column("clerk_user_id", sa.Text(), primary_key=True),
        sa.Column("sg_acquisition", sa.Text(), nullable=True),
        sa.Column(
            "attribution",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("source_summary", sa.Text(), nullable=False, server_default="direct"),
        sa.Column("captured_via", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_table(
        "signup_join_notices",
        sa.Column("clerk_user_id", sa.Text(), primary_key=True),
        sa.Column("account_kind", sa.Text(), nullable=False),
        sa.Column("source_summary", sa.Text(), nullable=False, server_default="direct"),
        sa.Column(
            "sent_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_table("signup_join_notices")
    op.drop_table("user_attributions")
    op.drop_column("self_serve_onboarding_enrollments", "recipient_first_name")
