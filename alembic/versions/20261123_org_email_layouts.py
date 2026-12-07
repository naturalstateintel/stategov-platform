"""Organization email layouts: the frame an organization's report emails go out in.

One row per organization that asked for its own frame (email_layout.py), for
example a colored column with the firm's people beside the report. The layout
is JSON, cleaned on every read. Rows are set by hand; nothing in the API writes
them. `organization.deleted` purges the row (account_purge._purge_owner).

Only a new table; nothing existing is altered.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261123_org_email_layouts"
down_revision = "20261113b_org_constant_contact"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "org_email_layouts",
        sa.Column("tenant_key", sa.Text(), primary_key=True),
        sa.Column("layout", postgresql.JSONB(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("org_email_layouts")
