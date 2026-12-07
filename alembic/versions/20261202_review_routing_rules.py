"""Add content-based review routing and opt-in digit lanes."""

import sqlalchemy as sa

from alembic import op

revision = "20261202_review_routing_rules"
down_revision = "20261202_bill_fiscal_impacts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "org_review_desks",
        sa.Column("digit_lanes_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "org_review_routing_rules",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("match_type", sa.Text(), nullable=False),
        sa.Column("match_value", sa.Text(), nullable=False),
        sa.Column("target_type", sa.Text(), nullable=False),
        sa.Column("target_value", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("match_type IN ('subject', 'code_title', 'keyword')"),
        sa.CheckConstraint("target_type IN ('section', 'analyst')"),
    )
    op.create_index(
        "uq_org_review_routing_rule",
        "org_review_routing_rules",
        [
            "tenant_key",
            "match_type",
            sa.text("lower(match_value)"),
            "target_type",
            sa.text("lower(target_value)"),
        ],
        unique=True,
    )
    op.create_index(
        "ix_org_review_routing_rules_tenant", "org_review_routing_rules", ["tenant_key"]
    )


def downgrade() -> None:
    op.drop_table("org_review_routing_rules")
    op.drop_column("org_review_desks", "digit_lanes_enabled")
