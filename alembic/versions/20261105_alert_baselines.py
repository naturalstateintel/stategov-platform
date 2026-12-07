"""Baseline bill watches atomically, including direct SQL inserts.

Only new watches are touched. Existing outbox rows are never replayed or drained.
"""

from alembic import op

revision = "20261105_alert_baselines"
down_revision = "20261028b_amend_chamber_alerts"
branch_labels = None
depends_on = None

BASELINE_SQL = r"""
CREATE FUNCTION baseline_bill_watch() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    watch_user uuid;
    watch_tenant text;
    watch_subscription uuid;
    current_bill bills%ROWTYPE;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.bill_id IS NOT DISTINCT FROM OLD.bill_id
        AND to_jsonb(NEW)->'user_id' IS NOT DISTINCT FROM to_jsonb(OLD)->'user_id' THEN
        RETURN NEW;
    END IF;
    IF TG_TABLE_NAME = 'tracked_bills' THEN
        watch_user := NEW.user_id;
    ELSE
        IF NEW.item_type <> 'bill' THEN RETURN NEW; END IF;
        watch_tenant := NEW.tenant_key;
        watch_subscription := NEW.id;
    END IF;
    SELECT * INTO current_bill FROM bills WHERE id = NEW.bill_id;
IF current_bill.disposition <> 'pending' THEN
INSERT INTO alert_events
                    (user_id, tenant_key, subscription_item_id, bill_id, event_type, payload, dispatched_at)
                SELECT
                    watch_user, watch_tenant, watch_subscription, NEW.bill_id, 'status_changed',
                    jsonb_build_object(
                        'new_disposition', current_bill.disposition,
                        'status', current_bill.status,
                        'last_action_date', current_bill.last_action_date,
                        'baseline', true
                    ),
                    now()
                WHERE NOT EXISTS (
                    SELECT 1 FROM alert_events
                    WHERE user_id IS NOT DISTINCT FROM watch_user AND subscription_item_id IS NOT DISTINCT FROM watch_subscription
                      AND bill_id = NEW.bill_id
                      AND event_type = 'status_changed'
                      AND payload->>'new_disposition' = current_bill.disposition
                );
END IF;
INSERT INTO alert_events
                (user_id, tenant_key, subscription_item_id, bill_id, event_type, payload, dispatched_at)
            SELECT
                watch_user, watch_tenant, watch_subscription, NEW.bill_id, 'amendment_filed',
                jsonb_build_object(
                    'amendment_number', a.amendment_number,
                    'chamber',          a.chamber,
                    'filed_date',       a.filed_date,
                    'baseline',         true
                ),
                now()
            FROM amendments a
            WHERE a.bill_id = NEW.bill_id
              AND NOT EXISTS (
                  SELECT 1 FROM alert_events e
                  WHERE e.user_id IS NOT DISTINCT FROM watch_user AND e.subscription_item_id IS NOT DISTINCT FROM watch_subscription
                    AND e.bill_id = NEW.bill_id
                    AND e.event_type = 'amendment_filed'
                    AND e.payload->>'amendment_number' = a.amendment_number
                    AND e.payload->>'chamber' IS NOT DISTINCT FROM a.chamber
              );
INSERT INTO alert_events
                (user_id, tenant_key, subscription_item_id, bill_id, event_type, payload, dispatched_at)
            SELECT
                watch_user, watch_tenant, watch_subscription, NEW.bill_id, 'amendment_status_changed',
                jsonb_build_object(
                    'amendment_number', a.amendment_number,
                    'chamber',          a.chamber,
                    'old_status',       'filed',
                    'new_status',       a.status,
                    'baseline',         true
                ),
                now()
            FROM amendments a
            WHERE a.bill_id = NEW.bill_id
              AND a.status <> 'filed'
              AND NOT EXISTS (
                  SELECT 1 FROM alert_events e
                  WHERE e.user_id IS NOT DISTINCT FROM watch_user AND e.subscription_item_id IS NOT DISTINCT FROM watch_subscription
                    AND e.bill_id = NEW.bill_id
                    AND e.event_type = 'amendment_status_changed'
                    AND e.payload->>'amendment_number' = a.amendment_number
                    AND e.payload->>'chamber' IS NOT DISTINCT FROM a.chamber
              );
INSERT INTO alert_events
                (user_id, tenant_key, subscription_item_id, bill_id, event_type, payload, dispatched_at)
            SELECT
                watch_user, watch_tenant, watch_subscription, NEW.bill_id, 'vote_recorded',
                jsonb_build_object('vote_id', rcv.id::text, 'baseline', true),
                now()
            FROM roll_call_votes rcv
            WHERE rcv.bill_id = NEW.bill_id
              AND NOT EXISTS (
                  SELECT 1 FROM alert_events e
                  WHERE e.user_id IS NOT DISTINCT FROM watch_user AND e.subscription_item_id IS NOT DISTINCT FROM watch_subscription
                    AND e.bill_id = NEW.bill_id
                    AND e.event_type = 'vote_recorded'
                    AND (e.payload->>'vote_id')::uuid = rcv.id
              );
    RETURN NEW;
END;
$$;
"""


def upgrade():
    op.execute(BASELINE_SQL)
    op.execute("""CREATE TABLE alert_email_cancellations (
        event_id uuid PRIMARY KEY REFERENCES alert_events(id) ON DELETE CASCADE,
        canceled_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("""CREATE FUNCTION cancel_watch_emails() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'UPDATE' THEN
            IF jsonb_build_array(to_jsonb(NEW)->'bill_id', to_jsonb(NEW)->'user_id',
                   to_jsonb(NEW)->'topic_terms', to_jsonb(NEW)->'exclude_terms',
                   to_jsonb(NEW)->'committee_id', to_jsonb(NEW)->'scheduled_meeting_id')
               IS NOT DISTINCT FROM
               jsonb_build_array(to_jsonb(OLD)->'bill_id', to_jsonb(OLD)->'user_id',
                   to_jsonb(OLD)->'topic_terms', to_jsonb(OLD)->'exclude_terms',
                   to_jsonb(OLD)->'committee_id', to_jsonb(OLD)->'scheduled_meeting_id') THEN
                RETURN NEW;
            END IF;
            NEW.created_at := clock_timestamp();
        END IF;
        IF TG_TABLE_NAME = 'tracked_bills' THEN
            INSERT INTO alert_email_cancellations(event_id)
            SELECT id FROM alert_events WHERE user_id = OLD.user_id
              AND bill_id = OLD.bill_id AND dispatched_at IS NULL
            ON CONFLICT DO NOTHING;
        ELSE
            INSERT INTO alert_email_cancellations(event_id)
            SELECT id FROM alert_events WHERE subscription_item_id = OLD.id
              AND dispatched_at IS NULL
            ON CONFLICT DO NOTHING;
        END IF;
        IF TG_OP = 'UPDATE' THEN RETURN NEW; END IF;
        RETURN OLD;
    END;
    $$""")

    op.execute(
        "CREATE TABLE alert_email_policy (id integer PRIMARY KEY CHECK (id = 1), started_at timestamptz NOT NULL)"
    )
    op.execute("INSERT INTO alert_email_policy VALUES (1, clock_timestamp())")
    op.execute("""CREATE TABLE alert_email_batches (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        recipient text NOT NULL,
        subject text NOT NULL,
        html_body text NOT NULL,
        text_body text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        sent_at timestamptz
    )""")
    op.execute("""CREATE TABLE alert_email_receipts (
        event_id uuid NOT NULL REFERENCES alert_events(id) ON DELETE CASCADE,
        recipient text NOT NULL,
        batch_id uuid NOT NULL REFERENCES alert_email_batches(id),
        PRIMARY KEY (event_id, recipient)
    )""")
    op.execute(
        "CREATE INDEX alert_email_batches_pending ON alert_email_batches(created_at) WHERE sent_at IS NULL"
    )

    for table in ("tracked_bills", "tenant_watch_subscriptions"):
        op.execute(
            f"CREATE TRIGGER cancel_watch_emails BEFORE DELETE OR UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION cancel_watch_emails()"
        )
        op.execute(
            f"CREATE TRIGGER baseline_bill_watch AFTER INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION baseline_bill_watch()"
        )


def downgrade():
    op.execute("DROP TABLE alert_email_policy")
    op.execute("DROP TABLE alert_email_receipts")
    op.execute("DROP TABLE alert_email_batches")
    for table in ("tracked_bills", "tenant_watch_subscriptions"):
        op.execute(f"DROP TRIGGER baseline_bill_watch ON {table}")
    op.execute("DROP FUNCTION baseline_bill_watch()")
    for table in ("tracked_bills", "tenant_watch_subscriptions"):
        op.execute(f"DROP TRIGGER cancel_watch_emails ON {table}")
    op.execute("DROP FUNCTION cancel_watch_emails()")
    op.execute("DROP TABLE alert_email_cancellations")
