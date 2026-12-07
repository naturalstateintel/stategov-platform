"""Publish a tenant-owned watch list at a unique public URL."""

from alembic import op

revision = "20261202_public_trackers"
down_revision = "20261202_stakeholder_registry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE org_public_trackers (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_key text NOT NULL,
            org_slug text NOT NULL CHECK (org_slug ~ '^[a-z0-9]+(?:-[a-z0-9]+)*$' AND org_slug <> 'demo'),
            slug text NOT NULL CHECK (slug ~ '^[a-z0-9]+(?:-[a-z0-9]+)*$'),
            organization_name text NOT NULL,
            title text NOT NULL,
            watch_list_id text NOT NULL,
            enabled boolean NOT NULL DEFAULT true,
            show_positions boolean NOT NULL DEFAULT true,
            published_at timestamptz NOT NULL DEFAULT now(),
            created_by text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (org_slug, slug),
            FOREIGN KEY (tenant_key, watch_list_id)
                REFERENCES tenant_watch_groups (tenant_key, watchlist_id) ON DELETE CASCADE
        )
    """)
    op.create_index("ix_org_public_trackers_tenant_key", "org_public_trackers", ["tenant_key"])


def downgrade() -> None:
    op.drop_table("org_public_trackers")
