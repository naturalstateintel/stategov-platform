"""Track legislator member_type, roster_status, and last_seen_in_roster_at.

Separates currently seated members, incoming -Elect members, and former
members so /api/legislators can serve a clean 135-seat roster without
dropping historical legislators referenced by past bills, votes, and hearings.
"""

import sqlalchemy as sa

from alembic import op

revision = "20261225_leg_roster_status"
down_revision = "20261224_usage_analytics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.add_column("legislators", sa.Column("member_type", sa.String(length=64), nullable=True))
    op.add_column(
        "legislators",
        sa.Column(
            "roster_status",
            sa.String(length=16),
            nullable=False,
            server_default="seated",
        ),
    )
    op.add_column(
        "legislators",
        sa.Column("last_seen_in_roster_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_legislators_roster_status",
        "legislators",
        "roster_status IN ('seated','elect','former')",
    )
    op.create_index("ix_legislators_roster_status", "legislators", ["roster_status"])

    # Immediate one-time backfill for known AR 2026/2027 transition rows so API
    # reads are accurate immediately after migration, before the next FTP poll.
    op.execute(
        """
        UPDATE legislators
        SET roster_status = 'former'
        WHERE jurisdiction = 'AR'
          AND arkleg_member_id IN ('337', '531', '583')
        """
    )
    op.execute(
        """
        UPDATE legislators
        SET roster_status = 'elect',
            member_type = CASE
                WHEN chamber = 'S' THEN 'Senator-Elect'
                WHEN chamber = 'H' THEN 'Representative-Elect'
                ELSE member_type
            END
        WHERE jurisdiction = 'AR'
          AND arkleg_member_id IN (
            '659','660','661','662','663','664','665','666','667','668',
            '669','670','671','672','673','674','675','676','677','678',
            '679','680','681','682','683','684','685','686',
            '688','689','690','691','692','693'
          )
        """
    )
    for member_id, dist in (
        ("688", "13"),
        ("689", "16"),
        ("691", "21"),
        ("692", "30"),
        ("693", "9"),
    ):
        op.execute(
            sa.text(
                "UPDATE legislators SET district = :dist "
                "WHERE jurisdiction = 'AR' AND arkleg_member_id = :mid "
                "AND (district IS NULL OR district IN ('', '0'))"
            ).bindparams(dist=dist, mid=member_id)
        )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_index("ix_legislators_roster_status", table_name="legislators")
    op.drop_constraint("ck_legislators_roster_status", "legislators", type_="check")
    op.drop_column("legislators", "last_seen_in_roster_at")
    op.drop_column("legislators", "roster_status")
    op.drop_column("legislators", "member_type")
