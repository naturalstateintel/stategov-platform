"""Unified alert control, Wave C: push devices and SMS verification.

docs/specs/unified-alert-control.md, Wave 3.

- notification_devices: one row per push token per account, for every
  platform (ios, android, web). The SMS and push adapters in
  workers/notification_router.py read it; a provider that reports a token
  invalid deactivates the row (active = FALSE, invalidated_at set).
  docket_devices (The Docket's anonymous app installs, no account) stays where
  it is: its rows have no user to belong to.
- user_sms_channels gains the phone-verification state (a hashed one-time
  code, its expiry and the attempts made against it) and the per-day SMS
  counter behind the daily safety cap.

Revision ids are capped at 32 characters by alembic_version.version_num.
"""

from alembic import op

revision = "20261202_notif_devices_sms"
down_revision = "20261202_unified_alert_ctrl"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE notification_devices (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            platform TEXT NOT NULL CHECK (platform IN ('ios', 'android', 'web')),
            token TEXT NOT NULL,
            label TEXT,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            invalidated_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_notification_devices_user_token "
        "ON notification_devices (user_id, token)"
    )
    op.execute(
        "CREATE INDEX ix_notification_devices_active "
        "ON notification_devices (user_id) WHERE active = TRUE"
    )
    # A token registered by a second account is taken off the first one.
    op.execute("CREATE INDEX ix_notification_devices_token ON notification_devices (token)")

    op.execute(
        """
        ALTER TABLE user_sms_channels
            ADD COLUMN verification_code_hash TEXT,
            ADD COLUMN verification_expires_at TIMESTAMPTZ,
            ADD COLUMN verification_attempts INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN daily_sms_count INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN daily_sms_date DATE
        """
    )
    # The inbound STOP/START webhook finds rows by number.
    op.execute(
        "CREATE INDEX ix_user_sms_channels_phone ON user_sms_channels (phone_e164) "
        "WHERE phone_e164 IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_user_sms_channels_phone")
    op.execute(
        """
        ALTER TABLE user_sms_channels
            DROP COLUMN IF EXISTS daily_sms_date,
            DROP COLUMN IF EXISTS daily_sms_count,
            DROP COLUMN IF EXISTS verification_attempts,
            DROP COLUMN IF EXISTS verification_expires_at,
            DROP COLUMN IF EXISTS verification_code_hash
        """
    )
    op.execute("DROP TABLE IF EXISTS notification_devices")
