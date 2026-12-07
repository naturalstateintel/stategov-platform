"""Tenant-scoped editorial records and their append-only history."""
from alembic import op

revision = "20261202_editorial_overlays"
down_revision = "20261202_onboarding_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE editorial_overlays (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            jurisdiction text NOT NULL CHECK (jurisdiction ~ '^[A-Z]{2}$'),
            operator_id text NOT NULL, operator_name text NOT NULL,
            target_type text NOT NULL CHECK (target_type IN ('bill','meeting','agenda_item')),
            target_id uuid NOT NULL,
            overlay_kind text NOT NULL CHECK (overlay_kind IN
                ('status_override','manual_event','field_override','editorial_note')),
            slot text NOT NULL, canonical_event_key text, event_changed_at timestamptz,
            payload jsonb NOT NULL, note text,
            status text NOT NULL DEFAULT 'active' CHECK (status IN
                ('active','reconciled','revoked','expired')),
            reconciled_by_source text, reconciled_at timestamptz, expires_at timestamptz,
            created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            updated_by text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
            revoked_by text, revoked_at timestamptz,
            UNIQUE (jurisdiction, operator_id, id)
        )
    """)
    op.execute("""CREATE UNIQUE INDEX editorial_active_slot ON editorial_overlays
        (jurisdiction, operator_id, target_id, target_type, overlay_kind, slot)
        WHERE status = 'active'""")
    op.execute("""CREATE INDEX editorial_event_key ON editorial_overlays (canonical_event_key)
        WHERE canonical_event_key IS NOT NULL""")
    op.execute("""CREATE INDEX editorial_target ON editorial_overlays (target_id)""")
    op.execute("""CREATE INDEX editorial_operator ON editorial_overlays (operator_id, jurisdiction)""")
    op.execute("""
        CREATE TABLE editorial_overlay_audit (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            jurisdiction text NOT NULL, operator_id text NOT NULL, overlay_id uuid,
            actor_id text NOT NULL, action text NOT NULL CHECK (action IN
                ('create','edit','revoke','reconcile','expire','export')),
            before_json jsonb, after_json jsonb, at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (jurisdiction, operator_id, overlay_id)
                REFERENCES editorial_overlays (jurisdiction, operator_id, id),
            CHECK ((action = 'export') = (overlay_id IS NULL))
        )
    """)
    op.execute("""CREATE INDEX editorial_audit_scope ON editorial_overlay_audit
        (operator_id, jurisdiction, id)""")
    op.execute("""
        CREATE FUNCTION editorial_record_change() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE verb text;
        BEGIN
            verb := CASE WHEN TG_OP = 'INSERT' THEN 'create'
                WHEN NEW.status = 'revoked' THEN 'revoke'
                WHEN NEW.status = 'reconciled' THEN 'reconcile'
                WHEN NEW.status = 'expired' THEN 'expire' ELSE 'edit' END;
            INSERT INTO editorial_overlay_audit
                (jurisdiction,operator_id,overlay_id,actor_id,action,before_json,after_json)
            VALUES (NEW.jurisdiction,NEW.operator_id,NEW.id,NEW.updated_by,verb,
                CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) END,to_jsonb(NEW));
            RETURN NEW;
        END $$
    """)
    op.execute("""CREATE TRIGGER editorial_change AFTER INSERT OR UPDATE ON editorial_overlays
        FOR EACH ROW EXECUTE FUNCTION editorial_record_change()""")
    op.execute("""CREATE FUNCTION editorial_audit_immutable() RETURNS trigger LANGUAGE plpgsql
        AS $$ BEGIN RAISE EXCEPTION 'Editorial audit history is append-only'; END $$""")
    op.execute("""CREATE TRIGGER editorial_audit_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
        ON editorial_overlay_audit FOR EACH STATEMENT EXECUTE FUNCTION editorial_audit_immutable()""")
    # A directly followed hearing can have no committee or bill assignment.
    op.execute("ALTER TABLE alert_events DROP CONSTRAINT ck_alert_events_scope")
    op.execute("""ALTER TABLE alert_events ADD CONSTRAINT ck_alert_events_scope CHECK (
        bill_id IS NOT NULL OR committee_id IS NOT NULL OR
        (payload ? 'editorial_overlay_id' AND payload->>'target_type'='meeting'
         AND payload ? 'meeting_id') IS TRUE) NOT VALID""")
    op.execute("""CREATE INDEX editorial_alert_recipient ON alert_events
        (bill_id, user_id, subscription_item_id) WHERE payload ? 'editorial_overlay_id'""")
    op.execute("""CREATE FUNCTION editorial_reported(uid uuid, sub_id uuid, bid uuid, source text)
        RETURNS boolean LANGUAGE sql STABLE AS $$
            SELECT EXISTS (SELECT 1 FROM alert_events e
                WHERE e.payload ? 'editorial_overlay_id' AND e.bill_id = bid
                  AND e.user_id IS NOT DISTINCT FROM uid
                  AND e.subscription_item_id IS NOT DISTINCT FROM sub_id
                  AND (sub_id IS NULL OR EXISTS (SELECT 1 FROM tenant_watch_subscriptions s
                       WHERE s.id=sub_id AND s.tenant_key=e.tenant_key))
                  AND (e.payload->'official_sources') ? source)
        $$""")


def downgrade() -> None:
    op.execute("DROP FUNCTION editorial_reported(uuid, uuid, uuid, text)")
    op.execute("DROP INDEX editorial_alert_recipient")
    op.execute("""DELETE FROM alert_events WHERE bill_id IS NULL AND committee_id IS NULL
        AND payload ? 'editorial_overlay_id'""")
    op.execute("ALTER TABLE alert_events DROP CONSTRAINT ck_alert_events_scope")
    op.execute("""ALTER TABLE alert_events ADD CONSTRAINT ck_alert_events_scope CHECK
        (bill_id IS NOT NULL OR committee_id IS NOT NULL)""")
    op.execute("DROP TABLE editorial_overlay_audit, editorial_overlays")
    op.execute("DROP FUNCTION editorial_record_change(), editorial_audit_immutable()")
