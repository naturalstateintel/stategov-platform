"""Remember retired list IDs independently of the short-lived row archive."""

from alembic import op

revision = "20261225_watch_deletions"
down_revision = "20261225_leg_roster_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS tenant_watch_deletions (
            tenant_key TEXT NOT NULL,
            watchlist_id TEXT NOT NULL,
            deleted_by TEXT NOT NULL,
            restore_token UUID NOT NULL,
            PRIMARY KEY (tenant_key, watchlist_id)
        )
    """)


def downgrade() -> None:
    # Delayed clients outlive a release. Preserve every marker and receipt
    # across rollback. The older schema tolerates this additional table.
    pass
