"""roll_call_votes + legislator_votes — recorded floor votes

Per-vote header in `roll_call_votes`, per-member positions in
`legislator_votes`. Source of truth is ArkLeg's per-vote HTML page
(`/Bills/Votes?...`). RCS numbers come from existing
`bill_actions.action_description` ("Roll call requested. RCS#NN").

Voice votes ("Sounding of the Ballot") are not ingested — they have no
per-member breakdown. The vote ingester filters those out before
hitting the network.

Revision ID: 0011_roll_call_votes
Revises: 0010_anomalies
Create Date: 2026-05-08

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0011_roll_call_votes"
down_revision: str | None = "0010_anomalies"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "roll_call_votes",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chamber", sa.String(8), nullable=False),
        sa.Column("arkleg_rcs", sa.String(32), nullable=False),
        sa.Column(
            "vote_date", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("motion", sa.Text, nullable=True),
        sa.Column("yeas", sa.Integer, nullable=False, server_default="0"),
        sa.Column("nays", sa.Integer, nullable=False, server_default="0"),
        sa.Column("present", sa.Integer, nullable=False, server_default="0"),
        sa.Column("non_voting", sa.Integer, nullable=False, server_default="0"),
        sa.Column("excused", sa.Integer, nullable=False, server_default="0"),
        sa.Column("source_url", sa.Text, nullable=True),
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
        sa.UniqueConstraint(
            "bill_id", "chamber", "arkleg_rcs", name="uq_roll_call_votes_natural"
        ),
    )
    op.create_index(
        "ix_roll_call_votes_bill_id", "roll_call_votes", ["bill_id"]
    )
    op.create_index(
        "ix_roll_call_votes_vote_date",
        "roll_call_votes",
        [sa.text("vote_date DESC")],
    )

    op.create_table(
        "legislator_votes",
        sa.Column(
            "vote_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("roll_call_votes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "legislator_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("legislators.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # Y=Yea, N=Nay, P=Present (recorded abstain), NV=Non-voting,
        # E=Excused. Mirrors ArkLeg's section headers exactly so
        # downstream rules don't need a translation layer.
        sa.Column("position", sa.String(2), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("vote_id", "legislator_id"),
        sa.CheckConstraint(
            "position IN ('Y', 'N', 'P', 'NV', 'E')",
            name="ck_legislator_votes_position",
        ),
    )
    op.create_index(
        "ix_legislator_votes_legislator_id",
        "legislator_votes",
        ["legislator_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_legislator_votes_legislator_id", table_name="legislator_votes"
    )
    op.drop_table("legislator_votes")
    op.drop_index("ix_roll_call_votes_vote_date", table_name="roll_call_votes")
    op.drop_index("ix_roll_call_votes_bill_id", table_name="roll_call_votes")
    op.drop_table("roll_call_votes")
