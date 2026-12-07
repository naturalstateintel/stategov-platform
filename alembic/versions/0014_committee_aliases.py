"""committee_aliases — taxonomy for hearing slug resolution

Step (a) of the media↔platform hearing join (C+aliases). See
`docs/media-platform-join-design.md`.

`committee_aliases` maps every observed committee name (FTPS canonical,
calendar-scrape abbreviation, hand-curated leadership/caucus naming) to
a single per-session `committees.id`. Per-session because `committees`
rows are themselves per-session; cross-session resolution layers above.

`committee_alias_history` is an append-only audit log of alias →
committee remappings (matches the reconciliation policy in CLAUDE.md —
never silently overwrite).

Revision ID: 0014_committee_aliases
Revises: 0013_alert_events
Create Date: 2026-05-20

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0014_committee_aliases"
down_revision: str | None = "0013_alert_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "committee_aliases",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "committee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("committees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("alias", sa.Text(), nullable=False),
        sa.Column("normalized", sa.Text(), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column(
            "first_seen",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "last_seen",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "source IN ('ftps_canonical', 'calendar_scrape', 'manual')",
            name="ck_committee_aliases_source",
        ),
        sa.UniqueConstraint(
            "session_id", "normalized", name="uq_committee_aliases_session_normalized"
        ),
    )
    op.create_index(
        "ix_committee_aliases_committee_id",
        "committee_aliases",
        ["committee_id"],
    )
    op.create_index(
        "ix_committee_aliases_session_id",
        "committee_aliases",
        ["session_id"],
    )

    op.create_table(
        "committee_alias_history",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "alias_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("committee_aliases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # SET NULL so audit rows survive committee GC at session rollover.
        sa.Column(
            "old_committee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("committees.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "new_committee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("committees.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_committee_alias_history_alias",
        "committee_alias_history",
        ["alias_id", sa.text("changed_at DESC")],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_committee_alias_history_alias", table_name="committee_alias_history"
    )
    op.drop_table("committee_alias_history")
    op.drop_index("ix_committee_aliases_session_id", table_name="committee_aliases")
    op.drop_index("ix_committee_aliases_committee_id", table_name="committee_aliases")
    op.drop_table("committee_aliases")
