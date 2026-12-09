"""Admin-verified Clerk user -> legislator links for server-to-server identity.

Additive only: creates the `legislator_links` table without locking `users`.
Self-declared `users.legislator_id` from `/me/preferences` stays separate and
never produces a verified timestamp on `GET /api/service/legislator-link/{id}`.

Revision ID: 20261211_w106j_legislator_links
Revises: 20261210_w106e_p0_fixes
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261211_w106j_legislator_links"
down_revision = "20261210_w106e_p0_fixes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.create_table(
        "legislator_links",
        sa.Column("clerk_user_id", sa.Text(), primary_key=True),
        sa.Column(
            "legislator_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("legislators.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "verified_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("verified_by", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_legislator_links_legislator_id",
        "legislator_links",
        ["legislator_id"],
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_index("ix_legislator_links_legislator_id", table_name="legislator_links")
    op.drop_table("legislator_links")
