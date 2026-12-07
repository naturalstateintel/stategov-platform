"""Organization audit log: who changed what in a workspace, and when.

One row per write to an organization's workspace (lists, positions, notes,
reports, the review desk, feedback requests, branding), per member or role
change Clerk reports, per export and per deletion. Rows name the object and
the fields touched, never the content written.

Append-only, enforced here and not only in code: a trigger refuses every
UPDATE and TRUNCATE, and refuses DELETE unless the transaction first runs
`SET LOCAL stategov.audit_purge = 'on'`, which only the retention sweep does
(org_audit.sweep_retention). The one UPDATE it lets through changes nothing
but Clerk ids (`user_…`, `org_…`): moving to a new Clerk instance rewrites
every stored id in one transaction (stategov-one scripts/clerk/remap-ids.py),
and a refusal here would roll the whole move back. An organization's rows are kept for its contract
term and deleted one year after the organization is deleted.

Only a new table; nothing existing is altered.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261116_org_audit_events"
down_revision = "20261113_org_review_desk"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "org_audit_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        # A Clerk user id, `clerk` for a change Clerk reported, or `staff:<name>`.
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("actor_role", sa.Text(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("object_type", sa.Text(), nullable=True),
        sa.Column("object_id", sa.Text(), nullable=True),
        sa.Column(
            "detail", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("ip", sa.Text(), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.CheckConstraint("tenant_key LIKE 'org:%'", name="ck_org_audit_events_org"),
    )
    op.create_index(
        "ix_org_audit_events_tenant_at", "org_audit_events", ["tenant_key", sa.text("id DESC")]
    )
    op.create_index(
        "ix_org_audit_events_deleted",
        "org_audit_events",
        ["tenant_key", "at"],
        postgresql_where=sa.text("action = 'org.deleted'"),
    )
    op.execute(
        """
        CREATE FUNCTION org_audit_events_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' AND current_setting('stategov.audit_purge', true) = 'on' THEN
                RETURN OLD;
            END IF;
            IF TG_OP = 'UPDATE'
               AND regexp_replace(to_jsonb(NEW)::text, '(user|org)_[A-Za-z0-9]{20,40}', '', 'g')
                 = regexp_replace(to_jsonb(OLD)::text, '(user|org)_[A-Za-z0-9]{20,40}', '', 'g') THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'org_audit_events is append-only (% refused)', TG_OP;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER org_audit_events_no_change BEFORE UPDATE OR DELETE ON org_audit_events "
        "FOR EACH ROW EXECUTE FUNCTION org_audit_events_append_only()"
    )
    op.execute(
        "CREATE TRIGGER org_audit_events_no_truncate BEFORE TRUNCATE ON org_audit_events "
        "FOR EACH STATEMENT EXECUTE FUNCTION org_audit_events_append_only()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS org_audit_events_no_truncate ON org_audit_events")
    op.execute("DROP TRIGGER IF EXISTS org_audit_events_no_change ON org_audit_events")
    op.drop_table("org_audit_events")
    op.execute("DROP FUNCTION IF EXISTS org_audit_events_append_only()")
