"""Let an organization keep reports and outgoing email with its admins."""

from alembic import op

revision = "20261227_reports_admin_only"
down_revision = "20261226_mcp_revocations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute(
        "ALTER TABLE org_ai_settings ADD COLUMN reports_admin_only BOOLEAN NOT NULL DEFAULT FALSE"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute("ALTER TABLE org_ai_settings DROP COLUMN reports_admin_only")
