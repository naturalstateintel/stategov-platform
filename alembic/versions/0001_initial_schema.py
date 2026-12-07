"""initial schema — canonical AR + tenants + entity resolution

Revision ID: 0001_initial
Revises:
Create Date: 2026-05-07

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ---- sessions ---------------------------------------------------------
    op.create_table(
        "sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("session_type", sa.String(32), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("code", name="uq_sessions_code"),
    )

    # ---- legislators ------------------------------------------------------
    op.create_table(
        "legislators",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("arkleg_member_id", sa.String(32), nullable=False),
        sa.Column("first_name", sa.String(128), nullable=True),
        sa.Column("last_name", sa.String(128), nullable=True),
        sa.Column("full_name", sa.String(256), nullable=False),
        sa.Column("chamber", sa.String(8), nullable=True),
        sa.Column("party", sa.String(8), nullable=True),
        sa.Column("district", sa.String(32), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "arkleg_member_id", name="uq_legislators_arkleg_member_id"
        ),
    )

    # ---- bills ------------------------------------------------------------
    op.create_table(
        "bills",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("bill_id", sa.String(32), nullable=False),
        sa.Column("chamber", sa.String(8), nullable=False),
        sa.Column("bill_type", sa.String(8), nullable=False),
        sa.Column("bill_number", sa.Integer(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("subtitle", sa.Text(), nullable=True),
        sa.Column("status", sa.String(64), nullable=True),
        sa.Column("introduced_date", sa.Date(), nullable=True),
        sa.Column("last_action_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("session_id", "bill_id", name="uq_bills_session_billid"),
    )
    op.create_index("ix_bills_session_id", "bills", ["session_id"])
    op.create_index("ix_bills_bill_id", "bills", ["bill_id"])

    # ---- bill_actions -----------------------------------------------------
    op.create_table(
        "bill_actions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("action_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("chamber", sa.String(8), nullable=True),
        sa.Column("action_code", sa.String(32), nullable=True),
        sa.Column("action_description", sa.Text(), nullable=True),
        sa.Column("sequence", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "bill_id", "action_date", "sequence", name="uq_bill_actions_natural"
        ),
    )
    op.create_index("ix_bill_actions_bill_id", "bill_actions", ["bill_id"])

    # ---- bill_sponsors ----------------------------------------------------
    op.create_table(
        "bill_sponsors",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "legislator_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("legislators.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sponsor_type", sa.String(32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "bill_id", "legislator_id", name="uq_bill_sponsors_natural"
        ),
    )
    op.create_index("ix_bill_sponsors_bill_id", "bill_sponsors", ["bill_id"])
    op.create_index(
        "ix_bill_sponsors_legislator_id", "bill_sponsors", ["legislator_id"]
    )

    # ---- amendments -------------------------------------------------------
    op.create_table(
        "amendments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("amendment_number", sa.String(32), nullable=False),
        sa.Column("chamber", sa.String(8), nullable=True),
        sa.Column(
            "adopted", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("filed_date", sa.Date(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "bill_id", "amendment_number", name="uq_amendments_natural"
        ),
    )
    op.create_index("ix_amendments_bill_id", "amendments", ["bill_id"])

    # ---- committees -------------------------------------------------------
    op.create_table(
        "committees",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("arkleg_committee_id", sa.String(32), nullable=True),
        sa.Column("name", sa.String(256), nullable=False),
        sa.Column("chamber", sa.String(8), nullable=True),
        sa.Column("committee_type", sa.String(32), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "session_id",
            "arkleg_committee_id",
            name="uq_committees_session_extid",
        ),
    )
    op.create_index("ix_committees_session_id", "committees", ["session_id"])
    op.create_index(
        "ix_committees_arkleg_committee_id",
        "committees",
        ["arkleg_committee_id"],
    )

    # ---- committee_agendas ------------------------------------------------
    op.create_table(
        "committee_agendas",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "committee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("committees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("meeting_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("bill_subtitle", sa.Text(), nullable=True),
        sa.Column("item_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "committee_id",
            "meeting_date",
            "item_order",
            name="uq_committee_agendas_natural",
        ),
    )
    op.create_index(
        "ix_committee_agendas_committee_id",
        "committee_agendas",
        ["committee_id"],
    )
    op.create_index(
        "ix_committee_agendas_meeting_date",
        "committee_agendas",
        ["meeting_date"],
    )
    op.create_index(
        "ix_committee_agendas_bill_id", "committee_agendas", ["bill_id"]
    )

    # ---- scheduled_meetings ----------------------------------------------
    op.create_table(
        "scheduled_meetings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "committee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("committees.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("meeting_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("location", sa.String(256), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_scheduled_meetings_committee_id",
        "scheduled_meetings",
        ["committee_id"],
    )
    op.create_index(
        "ix_scheduled_meetings_meeting_date",
        "scheduled_meetings",
        ["meeting_date"],
    )

    # ---- entities ---------------------------------------------------------
    op.create_table(
        "entities",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("canonical_name", sa.String(256), nullable=False),
        sa.Column("entity_type", sa.String(32), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )

    # ---- entity_aliases ---------------------------------------------------
    op.create_table(
        "entity_aliases",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("entities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("alias", sa.String(256), nullable=False),
        sa.Column("normalized", sa.String(256), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "alias", "source", name="uq_entity_aliases_alias_source"
        ),
    )
    op.create_index(
        "ix_entity_aliases_entity_id", "entity_aliases", ["entity_id"]
    )
    op.create_index(
        "ix_entity_aliases_normalized", "entity_aliases", ["normalized"]
    )

    # ---- tenants ----------------------------------------------------------
    op.create_table(
        "tenants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("clerk_org_id", sa.String(64), nullable=True),
        sa.Column("name", sa.String(256), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("clerk_org_id", name="uq_tenants_clerk_org_id"),
    )

    # ---- users ------------------------------------------------------------
    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("clerk_user_id", sa.String(64), nullable=False),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("email", sa.String(256), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("clerk_user_id", name="uq_users_clerk_user_id"),
    )
    op.create_index("ix_users_tenant_id", "users", ["tenant_id"])

    # ---- org_modules ------------------------------------------------------
    op.create_table(
        "org_modules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("module_name", sa.String(64), nullable=False),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("enabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "tenant_id", "module_name", name="uq_org_modules_natural"
        ),
    )
    op.create_index("ix_org_modules_tenant_id", "org_modules", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_org_modules_tenant_id", table_name="org_modules")
    op.drop_table("org_modules")

    op.drop_index("ix_users_tenant_id", table_name="users")
    op.drop_table("users")

    op.drop_table("tenants")

    op.drop_index("ix_entity_aliases_normalized", table_name="entity_aliases")
    op.drop_index("ix_entity_aliases_entity_id", table_name="entity_aliases")
    op.drop_table("entity_aliases")

    op.drop_table("entities")

    op.drop_index(
        "ix_scheduled_meetings_meeting_date", table_name="scheduled_meetings"
    )
    op.drop_index(
        "ix_scheduled_meetings_committee_id", table_name="scheduled_meetings"
    )
    op.drop_table("scheduled_meetings")

    op.drop_index(
        "ix_committee_agendas_bill_id", table_name="committee_agendas"
    )
    op.drop_index(
        "ix_committee_agendas_meeting_date", table_name="committee_agendas"
    )
    op.drop_index(
        "ix_committee_agendas_committee_id", table_name="committee_agendas"
    )
    op.drop_table("committee_agendas")

    op.drop_index(
        "ix_committees_arkleg_committee_id", table_name="committees"
    )
    op.drop_index("ix_committees_session_id", table_name="committees")
    op.drop_table("committees")

    op.drop_index("ix_amendments_bill_id", table_name="amendments")
    op.drop_table("amendments")

    op.drop_index(
        "ix_bill_sponsors_legislator_id", table_name="bill_sponsors"
    )
    op.drop_index("ix_bill_sponsors_bill_id", table_name="bill_sponsors")
    op.drop_table("bill_sponsors")

    op.drop_index("ix_bill_actions_bill_id", table_name="bill_actions")
    op.drop_table("bill_actions")

    op.drop_index("ix_bills_bill_id", table_name="bills")
    op.drop_index("ix_bills_session_id", table_name="bills")
    op.drop_table("bills")

    op.drop_table("legislators")

    op.drop_table("sessions")
