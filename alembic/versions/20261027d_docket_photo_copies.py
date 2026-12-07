"""docket photo copies: our copy of each approved member photo.

County sites can refuse a browser's image request (Garland County's bot
check answered headless Chrome with a 429 and ``Cross-Origin-Resource-Policy:
same-origin``), and the app then shows initials. ``local_photo_copies`` holds
the exact bytes a person approved, keyed by their SHA-256, and
``local_members.photo_sha256`` points a member at that copy, which
``GET /api/docket/photos/{sha256}.{ext}`` serves. Additive only: one new
table and one nullable column.

Revision ID: 20261027d_docket_photo_copies
Revises: 20261027c_committee_relink
Create Date: 2026-10-27
"""

from __future__ import annotations

from alembic import op

revision = "20261027d_docket_photo_copies"
down_revision = "20261027c_committee_relink"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE local_photo_copies (
            sha256 VARCHAR(64) PRIMARY KEY,
            content_type VARCHAR(32) NOT NULL,
            data BYTEA NOT NULL,
            size INTEGER NOT NULL,
            origin_url TEXT NOT NULL,
            fetched_at TIMESTAMPTZ NOT NULL,
            checked_at TIMESTAMPTZ,
            check_status VARCHAR(16),
            check_sha256 VARCHAR(64),
            check_note TEXT,
            changed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "ALTER TABLE local_members ADD COLUMN photo_sha256 VARCHAR(64)"
        " REFERENCES local_photo_copies (sha256) ON DELETE SET NULL"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE local_members DROP COLUMN photo_sha256")
    op.execute("DROP TABLE local_photo_copies")
