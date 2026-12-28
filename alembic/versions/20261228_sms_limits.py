"""Monthly text limits, and texts about every followed bill unless someone narrows them.

Additive: the live code neither reads nor writes the new columns or table.
"""

from alembic import op

revision = "20261228_sms_limits"
down_revision = "20261227_reports_admin_only"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute(
        "ALTER TABLE user_sms_channels "
        "ALTER COLUMN hot_bills_only SET DEFAULT FALSE, "
        "ADD COLUMN monthly_sms_count INT NOT NULL DEFAULT 0, "
        "ADD COLUMN monthly_sms_month DATE"
    )
    op.execute(
        """
        CREATE TABLE sms_monthly_usage (
            month DATE PRIMARY KEY,
            texts INT NOT NULL DEFAULT 0,
            segments INT NOT NULL DEFAULT 0,
            notice_sent_for INT,
            stop_sent_for INT
        )
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute("DROP TABLE IF EXISTS sms_monthly_usage")
    op.execute(
        "ALTER TABLE user_sms_channels "
        "ALTER COLUMN hot_bills_only SET DEFAULT TRUE, "
        "DROP COLUMN IF EXISTS monthly_sms_month, "
        "DROP COLUMN IF EXISTS monthly_sms_count"
    )
