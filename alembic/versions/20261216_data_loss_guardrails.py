"""Data-loss guardrails: BEFORE DELETE tenant row archive, delete-guard audit index, and org state watermarks.

Additive migration:
- `tenant_row_archive`: append-only JSONB archive populated by a BEFORE DELETE
  trigger on all 28 customer-authored tables, allowing sub-10-second per-tenant
  restores without touching DB volume backups.
- `org_state_watermarks`: rolling high-water counts per organization for the
  data-loss watchdog worker.
- `ix_org_audit_events_guard_window`: composite index on `org_audit_events`
  for sub-millisecond delete-velocity circuit breaker queries.

Revision ID: 20261216_data_loss_guardrails
Revises: 20261215_w106n_recap_in_app
Create Date: 2026-12-10
"""

from __future__ import annotations

from alembic import op

revision = "20261216_data_loss_guardrails"
down_revision = "20261215_w106n_recap_in_app"
branch_labels = None
depends_on = None

PROTECTED_TABLES: tuple[str, ...] = (
    # Watch lists & follows
    "tenant_watch_groups",
    "tenant_watch_subscriptions",
    "tenant_watch_group_alerts",
    "tenant_watch_settings",
    "watch_list_viewer_grants",
    "watch_list_keyword_ignores",
    # Organization workspace
    "org_bill_records",
    "org_bill_notes",
    "org_saved_reports",
    "org_reports",
    "org_report_templates",
    "org_branding",
    "org_feedback_requests",
    "org_experts",
    "org_feedback_positions",
    "org_alert_routing",
    "org_alert_levels",
    "org_public_trackers",
    "org_constant_contact",
    "org_email_layouts",
    # Review & membership state
    "org_member_roles",
    "org_member_list_scope",
    "org_review_bills",
    "org_review_entries",
    "org_review_annotations",
    "review_requests",
    "review_recipients",
    "review_comments",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS tenant_row_archive (
            id            BIGSERIAL PRIMARY KEY,
            archived_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            txid          BIGINT NOT NULL DEFAULT pg_current_xact_id()::text::bigint,
            table_name    TEXT NOT NULL,
            tenant_key    TEXT,
            org_id        TEXT,
            actor_id      TEXT,
            delete_reason TEXT,
            row_data      JSONB NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_tenant_row_archive_tenant_time
            ON tenant_row_archive (tenant_key, archived_at DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_tenant_row_archive_table_time
            ON tenant_row_archive (table_name, archived_at DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_tenant_row_archive_txid
            ON tenant_row_archive (txid)
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION archive_deleted_tenant_row()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_row        JSONB := to_jsonb(OLD);
            v_tenant_key TEXT  := COALESCE(
                NULLIF(v_row->>'tenant_key', ''),
                CASE
                    WHEN v_row ? 'org_id' AND NULLIF(v_row->>'org_id', '') IS NOT NULL
                    THEN 'org:' || (v_row->>'org_id')
                    ELSE NULL
                END
            );
            v_org_id     TEXT  := COALESCE(
                NULLIF(v_row->>'org_id', ''),
                CASE
                    WHEN v_tenant_key LIKE 'org:%'
                    THEN substring(v_tenant_key FROM 5)
                    ELSE NULL
                END
            );
        BEGIN
            IF current_setting('app.skip_row_archive', true) = 'on' THEN
                RETURN OLD;
            END IF;

            INSERT INTO tenant_row_archive
                (table_name, tenant_key, org_id, actor_id, delete_reason, row_data)
            VALUES (
                TG_TABLE_NAME,
                v_tenant_key,
                v_org_id,
                NULLIF(current_setting('app.actor_id', true), ''),
                NULLIF(current_setting('app.delete_reason', true), ''),
                v_row
            );
            RETURN OLD;
        END;
        $$
        """
    )

    for tbl in PROTECTED_TABLES:
        trg = f"trg_archive_del_{tbl}"
        op.execute(f"DROP TRIGGER IF EXISTS {trg} ON {tbl}")
        op.execute(
            f"""
            CREATE TRIGGER {trg}
            BEFORE DELETE ON {tbl}
            FOR EACH ROW
            EXECUTE FUNCTION archive_deleted_tenant_row()
            """
        )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS org_state_watermarks (
            tenant_key          TEXT PRIMARY KEY,
            captured_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            lists_count         INT NOT NULL DEFAULT 0,
            follows_count       INT NOT NULL DEFAULT 0,
            reports_count       INT NOT NULL DEFAULT 0,
            notes_count         INT NOT NULL DEFAULT 0,
            feedback_count      INT NOT NULL DEFAULT 0,
            alert_routing_count INT NOT NULL DEFAULT 0,
            last_alert_at       TIMESTAMPTZ
        )
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_org_audit_events_guard_window
            ON org_audit_events (tenant_key, actor_id, action, at DESC)
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute("DROP INDEX IF EXISTS ix_org_audit_events_guard_window")
    op.execute("DROP TABLE IF EXISTS org_state_watermarks")
    for tbl in reversed(PROTECTED_TABLES):
        op.execute(f"DROP TRIGGER IF EXISTS trg_archive_del_{tbl} ON {tbl}")
    op.execute("DROP FUNCTION IF EXISTS archive_deleted_tenant_row()")
    op.execute("DROP TABLE IF EXISTS tenant_row_archive")
