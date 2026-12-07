"""Unified alert control: org/member alert policies, SMS channel, delivery ledger.

Four tables (docs/specs/unified-alert-control.md, section 3):

- org_alert_policies: one row per organization workspace; default cadence per
  (category, channel) cell, per-cell lock flags, and the org digest schedule.
- user_alert_policies: sparse member overrides per (user, workspace); NULL
  tenant_key is a personal (non-org) workspace.
- user_sms_channels: verified phone, opt-in and carrier STOP state.
- notification_deliveries: the unified per-channel delivery ledger.

Revision ids are capped at 32 characters by alembic_version.version_num.
"""

from alembic import op

revision = "20261202_unified_alert_ctrl"
down_revision = "20261202_bill_subjects"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE org_alert_policies (
            tenant_key TEXT PRIMARY KEY,
            rules JSONB NOT NULL DEFAULT '{}'::jsonb,
            digest_schedule JSONB NOT NULL DEFAULT '{}'::jsonb,
            revision INTEGER NOT NULL DEFAULT 1,
            updated_by UUID REFERENCES users(id),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE user_alert_policies (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            tenant_key TEXT,
            rules JSONB NOT NULL DEFAULT '{}'::jsonb,
            digest_schedule JSONB,
            digest_schedule_locked_by_admin BOOLEAN NOT NULL DEFAULT FALSE,
            revision INTEGER NOT NULL DEFAULT 1,
            updated_by UUID REFERENCES users(id),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_user_alert_policies_user_tenant "
        "ON user_alert_policies (user_id, COALESCE(tenant_key, ''))"
    )
    op.execute(
        "CREATE INDEX ix_user_alert_policies_tenant ON user_alert_policies (tenant_key) "
        "WHERE tenant_key IS NOT NULL"
    )
    op.execute(
        """
        CREATE TABLE user_sms_channels (
            user_id UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            phone_e164 TEXT,
            verified_at TIMESTAMPTZ,
            opted_in_at TIMESTAMPTZ,
            opted_out_at TIMESTAMPTZ
        )
        """
    )
    op.execute(
        """
        CREATE TABLE notification_deliveries (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            alert_event_id UUID NOT NULL REFERENCES alert_events(id) ON DELETE CASCADE,
            user_id UUID REFERENCES users(id) ON DELETE CASCADE,
            subscriber_id UUID REFERENCES email_subscribers(id) ON DELETE CASCADE,
            tenant_key TEXT,
            channel TEXT NOT NULL CHECK (channel IN ('in_app', 'email', 'sms', 'push')),
            cadence TEXT NOT NULL CHECK (cadence IN ('immediate', 'digest')),
            status TEXT NOT NULL CHECK (
                status IN ('pending', 'sending', 'sent', 'failed', 'suppressed', 'quarantined')
            ),
            scheduled_for TIMESTAMPTZ NOT NULL,
            batch_key TEXT,
            idempotency_key TEXT UNIQUE NOT NULL,
            provider_message_id TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            sent_at TIMESTAMPTZ
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_notification_deliveries_due "
        "ON notification_deliveries (status, scheduled_for) "
        "WHERE status IN ('pending', 'failed')"
    )
    op.execute(
        "CREATE INDEX ix_notification_deliveries_event ON notification_deliveries (alert_event_id)"
    )
    op.execute(
        "CREATE INDEX ix_notification_deliveries_batch "
        "ON notification_deliveries (batch_key) WHERE batch_key IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS notification_deliveries")
    op.execute("DROP TABLE IF EXISTS user_sms_channels")
    op.execute("DROP TABLE IF EXISTS user_alert_policies")
    op.execute("DROP TABLE IF EXISTS org_alert_policies")
