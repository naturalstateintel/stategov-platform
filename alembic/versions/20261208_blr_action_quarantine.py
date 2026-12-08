"""BLR action validation: per-action quarantine and moderation overlays.

- `bill_actions.validation_status`: clean | quarantined | suppressed | approved.
  Only clean and approved rows feed bills.status/disposition, the public
  timeline and alert emission. Stamped by workers/blr_validator.py each poll
  and immediately by the moderation overlays below.
- `bill_action_quarantine`: the ledger of suspect rows (rule, prior state,
  suspect row, candidate bills, linked anomaly) and how each was resolved.
  Keyed by action UUID, which the ingester reuses across full refreshes.
- `editorial_overlays`: new kinds `suppress_action`, `approve_quarantined`
  (target `bill_action`) and `hide_bill` (target `bill`).
- `bill_is_hidden(uuid)`: true while an active `hide_bill` overlay exists. The
  `bill_watchers` view (every alert emitter joins it) drops hidden bills.

Revision ID: 20261208_blr_action_quarantine
Revises: 20261208_feedback_digest_runs
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "20261208_blr_action_quarantine"
down_revision = "20261208_feedback_digest_runs"
branch_labels = None
depends_on = None

_WATCHERS = """
CREATE VIEW bill_watchers AS
SELECT
    tb.user_id,
    NULL::text  AS tenant_key,
    NULL::uuid  AS subscription_item_id,
    tb.bill_id,
    tb.created_at AS watcher_since
FROM tracked_bills tb
{hidden_user}
UNION ALL
SELECT
    NULL::uuid,
    s.tenant_key,
    s.id,
    s.bill_id,
    s.created_at
FROM tenant_watch_subscriptions s
WHERE s.item_type = 'bill'{hidden_tenant}
"""


def upgrade() -> None:
    op.execute("""
        ALTER TABLE bill_actions ADD COLUMN validation_status varchar(16) NOT NULL DEFAULT 'clean'
            CONSTRAINT ck_bill_actions_validation_status
            CHECK (validation_status IN ('clean','quarantined','suppressed','approved'))
    """)
    op.execute("""CREATE INDEX ix_bill_actions_withheld ON bill_actions (bill_id)
        WHERE validation_status <> 'clean'""")
    op.execute("""
        CREATE TABLE bill_action_quarantine (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            action_id uuid NOT NULL,
            bill_id uuid NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
            rule varchar(8) NOT NULL,
            detail text,
            status varchar(16) NOT NULL CHECK (status IN
                ('grace','flagged','quarantined','reconciled','cleared','approved','suppressed')),
            polls_seen integer NOT NULL DEFAULT 1,
            suspect_row jsonb NOT NULL,
            prior_state jsonb NOT NULL DEFAULT '{}'::jsonb,
            candidate_bills jsonb NOT NULL DEFAULT '[]'::jsonb,
            anomaly_id uuid REFERENCES anomalies(id) ON DELETE SET NULL,
            first_seen_at timestamptz NOT NULL DEFAULT now(),
            last_seen_at timestamptz NOT NULL DEFAULT now(),
            resolved_at timestamptz,
            resolution text
        )
    """)
    op.execute("""CREATE UNIQUE INDEX uq_bill_action_quarantine_open ON bill_action_quarantine
        (action_id) WHERE status IN ('grace','flagged','quarantined')""")
    op.execute("CREATE INDEX ix_bill_action_quarantine_bill ON bill_action_quarantine (bill_id)")
    op.execute("ALTER TABLE editorial_overlays DROP CONSTRAINT editorial_overlays_target_type_check")
    op.execute("""ALTER TABLE editorial_overlays ADD CONSTRAINT editorial_overlays_target_type_check
        CHECK (target_type IN ('bill','meeting','agenda_item','bill_action'))""")
    op.execute("ALTER TABLE editorial_overlays DROP CONSTRAINT editorial_overlays_overlay_kind_check")
    op.execute("""ALTER TABLE editorial_overlays ADD CONSTRAINT editorial_overlays_overlay_kind_check
        CHECK (overlay_kind IN ('status_override','manual_event','field_override','editorial_note',
            'suppress_action','approve_quarantined','hide_bill'))""")
    op.execute("""CREATE INDEX editorial_moderation ON editorial_overlays (target_id, overlay_kind)
        WHERE status = 'active' AND overlay_kind IN ('suppress_action','approve_quarantined','hide_bill')""")
    op.execute("""
        CREATE FUNCTION bill_is_hidden(bid uuid) RETURNS boolean LANGUAGE sql STABLE AS $$
            SELECT EXISTS (SELECT 1 FROM editorial_overlays o
                WHERE o.target_id = bid AND o.target_type = 'bill' AND o.overlay_kind = 'hide_bill'
                  AND o.status = 'active' AND (o.expires_at IS NULL OR o.expires_at > now()))
        $$
    """)
    op.execute("DROP VIEW bill_watchers")
    op.execute(_WATCHERS.format(
        hidden_user="WHERE NOT bill_is_hidden(tb.bill_id)",
        hidden_tenant="\n  AND NOT bill_is_hidden(s.bill_id)",
    ))


def downgrade() -> None:
    op.execute("DROP VIEW bill_watchers")
    op.execute(_WATCHERS.format(hidden_user="", hidden_tenant=""))
    op.execute("DROP FUNCTION bill_is_hidden(uuid)")
    op.execute("DROP INDEX editorial_moderation")
    op.execute("""UPDATE editorial_overlays SET status = 'revoked', revoked_at = now(), revoked_by = 'migration',
        updated_by = 'migration', updated_at = now()
        WHERE overlay_kind IN ('suppress_action','approve_quarantined','hide_bill') AND status = 'active'""")
    op.execute("ALTER TABLE editorial_overlays DROP CONSTRAINT editorial_overlays_overlay_kind_check")
    op.execute("""ALTER TABLE editorial_overlays ADD CONSTRAINT editorial_overlays_overlay_kind_check
        CHECK (overlay_kind IN ('status_override','manual_event','field_override','editorial_note')) NOT VALID""")
    op.execute("ALTER TABLE editorial_overlays DROP CONSTRAINT editorial_overlays_target_type_check")
    op.execute("""ALTER TABLE editorial_overlays ADD CONSTRAINT editorial_overlays_target_type_check
        CHECK (target_type IN ('bill','meeting','agenda_item')) NOT VALID""")
    op.execute("DROP TABLE bill_action_quarantine")
    op.execute("DROP INDEX ix_bill_actions_withheld")
    op.execute("ALTER TABLE bill_actions DROP COLUMN validation_status")
