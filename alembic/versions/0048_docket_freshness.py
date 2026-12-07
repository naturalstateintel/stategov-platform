"""Docket freshness: when each source and body was last checked and last changed.

Adds changed_at and file_created_at to local_source_documents, and the last
check result plus typical posting lags to local_bodies. Additive only.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0048_docket_freshness"
down_revision = "0047_docket_local_bodies"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "local_source_documents",
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "local_source_documents",
        sa.Column("file_created_at", sa.DateTime(timezone=True), nullable=True),
    )
    # Last content change: the newest logged sha256 change, else first seen.
    op.execute(
        """
        UPDATE local_source_documents s
        SET changed_at = COALESCE(
            (SELECT max(c.changed_at) FROM local_change_log c
             WHERE c.table_name = 'local_source_documents'
               AND c.field = 'sha256' AND c.row_id = s.id::text),
            s.created_at)
        """
    )
    op.add_column("local_bodies", sa.Column("checked_at", sa.DateTime(timezone=True)))
    op.add_column("local_bodies", sa.Column("check_status", sa.String(length=16)))
    op.add_column("local_bodies", sa.Column("check_note", sa.Text()))
    op.add_column("local_bodies", sa.Column("changed_at", sa.DateTime(timezone=True)))
    op.add_column(
        "local_bodies",
        sa.Column(
            "typical_lags",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade():
    for col in ("typical_lags", "changed_at", "check_note", "check_status", "checked_at"):
        op.drop_column("local_bodies", col)
    op.drop_column("local_source_documents", "file_created_at")
    op.drop_column("local_source_documents", "changed_at")
