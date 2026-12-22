"""Durable delivery of scoped MCP revocations."""

from alembic import op

revision = "20261226_mcp_revocations"
down_revision = "20261225_watch_deletions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE mcp_revocations (
            id BIGSERIAL PRIMARY KEY,
            member_org TEXT,
            member_user TEXT,
            cutoff TIMESTAMPTZ NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK (member_org IS NOT NULL OR member_user IS NOT NULL)
        )
    """)


def downgrade() -> None:
    # Never silently discard undelivered revocations during rollback.
    op.execute("LOCK TABLE mcp_revocations IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().exec_driver_sql("SELECT 1 FROM mcp_revocations LIMIT 1").first():
        raise RuntimeError("Drain the MCP revocation queue before downgrade")
    op.drop_table("mcp_revocations")
