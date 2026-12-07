"""docket_member_photos: an official portrait for a local member.

Additive only: two nullable columns on local_members. ``photo_url`` is the
image on the body's own roster page; ``photo_source_id`` is that roster page's
local_source_documents row. Both stay null until a person approves the pairing
in the body's review file (docket/photos.py), so this migration shows no photo
anywhere.

Revision ID: 20261027b_docket_member_photos
Revises: 20261027a_docket_polite
Create Date: 2026-10-27
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261027b_docket_member_photos"
down_revision = "20261027a_docket_polite"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("local_members", sa.Column("photo_url", sa.Text(), nullable=True))
    op.add_column("local_members", sa.Column("photo_source_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "local_members_photo_source_id_fkey",
        "local_members",
        "local_source_documents",
        ["photo_source_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        op.f("ix_local_members_photo_source_id"),
        "local_members",
        ["photo_source_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_local_members_photo_source_id"), table_name="local_members")
    op.drop_constraint("local_members_photo_source_id_fkey", "local_members", type_="foreignkey")
    op.drop_column("local_members", "photo_source_id")
    op.drop_column("local_members", "photo_url")
