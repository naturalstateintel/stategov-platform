"""Record explicit list invitations and their claims."""

from alembic import op

revision = "20261222_lead_grants"
down_revision = "20261221_people_db"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute("""
        CREATE TABLE pending_watch_list_grants (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            org_id text NOT NULL,
            email_lower text NOT NULL,
            list_id text NOT NULL,
            invited_by text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            claimed_at timestamptz,
            claimed_user_id text,
            CHECK ((claimed_at IS NULL) = (claimed_user_id IS NULL))
        )
    """)
    # Reinviting an address must preserve the previous user's claim history.
    op.execute("""
        CREATE UNIQUE INDEX ix_pending_watch_list_grants_email
        ON pending_watch_list_grants (email_lower, org_id, list_id) WHERE claimed_at IS NULL
    """)
    op.execute("""
        CREATE INDEX ix_pending_watch_list_grants_list
        ON pending_watch_list_grants (org_id, list_id, email_lower)
    """)
    op.execute("""
        CREATE INDEX ix_pending_watch_list_grants_claimed_user
        ON pending_watch_list_grants (claimed_user_id) WHERE claimed_user_id IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_table("pending_watch_list_grants")
