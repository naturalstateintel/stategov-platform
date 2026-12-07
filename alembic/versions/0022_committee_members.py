"""committee_members table — committee rosters scraped from ArkLeg web pages.

Each row links a committee to a legislator with their role (chair/vice_chair/
co_chair/member). Membership isn't in the FTP feed; it's scraped from
/Committees/Roster and resolved to legislators by exact full-name match
(ambiguous/unmatched members are skipped, never guessed).

Revision ID: 0022_committee_members
Revises: 0021_agenda_snapshots
Create Date: 2026-05-30
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0022_committee_members"
down_revision = "0021_agenda_snapshots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "committee_members",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "committee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("committees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "legislator_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("legislators.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "role",
            sa.String(32),
            nullable=False,
            server_default=sa.text("'member'"),
        ),
        sa.Column("chamber", sa.String(16), nullable=True),
        sa.Column(
            "synced_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "committee_id", "legislator_id", name="uq_committee_member"
        ),
    )
    op.create_index(
        "ix_committee_members_committee", "committee_members", ["committee_id"]
    )
    op.create_index(
        "ix_committee_members_legislator", "committee_members", ["legislator_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_committee_members_legislator", table_name="committee_members")
    op.drop_index("ix_committee_members_committee", table_name="committee_members")
    op.drop_table("committee_members")
