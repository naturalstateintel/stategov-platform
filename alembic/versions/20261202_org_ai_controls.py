"""Persist organization AI settings independently of workspace provisioning."""

from alembic import op

revision = "20261202_org_ai_controls"
down_revision = "20261202_public_trackers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE org_ai_settings (
            tenant_key TEXT PRIMARY KEY,
            ai_summaries_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            ai_connectors_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            revision INTEGER NOT NULL DEFAULT 1,
            updated_by TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)


def downgrade() -> None:
    op.drop_table("org_ai_settings")
