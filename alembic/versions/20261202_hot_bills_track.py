"""Hot Bills: the bills a person pins for text alerts.

- user_hot_bills: one row per (account, workspace, bill) pin. A personal
  workspace has tenant_key NULL, an organization workspace `org:<id>`, the same
  scoping user_alert_policies uses. `bill_ref` is the app's bill key
  (`<session>:<bill>`, optionally prefixed `bill:`), the key org_bill_records
  and the org mail use.
- user_sms_channels.hot_bills_only: when TRUE (the default) the notification
  router texts a bill alert only for a pinned Hot Bill. Turning it off texts
  every bill alert the policy allows.

Revision ids are capped at 32 characters by alembic_version.version_num.
"""

from alembic import op

revision = "20261202_hot_bills_track"
down_revision = "20261202_notif_devices_sms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE user_hot_bills (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            tenant_key TEXT,
            bill_ref TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_user_hot_bills_user_tenant_ref "
        "ON user_hot_bills (user_id, (COALESCE(tenant_key, '')), bill_ref)"
    )
    op.execute("CREATE INDEX ix_user_hot_bills_user_tenant ON user_hot_bills (user_id, tenant_key)")
    op.execute(
        "ALTER TABLE user_sms_channels "
        "ADD COLUMN hot_bills_only BOOLEAN NOT NULL DEFAULT TRUE"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE user_sms_channels DROP COLUMN IF EXISTS hot_bills_only")
    op.execute("DROP TABLE IF EXISTS user_hot_bills")
