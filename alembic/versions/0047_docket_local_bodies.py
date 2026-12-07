"""Docket local bodies: city, county and school-board meetings, items,
outcomes, roll calls, members, boundaries and their source documents.

All tables are new and prefixed local_. Nothing existing is touched.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0047_docket_local_bodies"
down_revision = "0046_ar_action_import_baselines"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "local_source_documents",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("publisher", sa.String(length=160), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("content_type", sa.String(length=80), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("text_method", sa.String(length=16), nullable=True),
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
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("url"),
    )
    op.create_table(
        "local_boundaries",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("layer", sa.String(length=24), nullable=False),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("number", sa.String(length=16), nullable=True),
        sa.Column("label", sa.String(length=160), nullable=False),
        sa.Column("geometry", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("bbox", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("properties", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source_id", sa.UUID(), nullable=True),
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
        sa.ForeignKeyConstraint(["source_id"], ["local_source_documents.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("layer", "key", name="uq_local_boundaries_layer_key"),
    )
    op.create_index(op.f("ix_local_boundaries_layer"), "local_boundaries", ["layer"], unique=False)
    op.create_index(
        op.f("ix_local_boundaries_source_id"), "local_boundaries", ["source_id"], unique=False
    )
    op.create_table(
        "local_change_log",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("table_name", sa.String(length=48), nullable=False),
        sa.Column("row_id", sa.String(length=64), nullable=False),
        sa.Column("field", sa.String(length=64), nullable=False),
        sa.Column("old_value", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("new_value", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("source_id", sa.UUID(), nullable=True),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["source_id"], ["local_source_documents.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_local_change_log_row_id"), "local_change_log", ["row_id"], unique=False
    )
    op.create_index(
        op.f("ix_local_change_log_source_id"), "local_change_log", ["source_id"], unique=False
    )
    op.create_table(
        "local_jurisdictions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("level", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("geoid", sa.String(length=16), nullable=True),
        sa.Column("source_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["source_id"], ["local_source_documents.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
    )
    op.create_index(
        op.f("ix_local_jurisdictions_source_id"), "local_jurisdictions", ["source_id"], unique=False
    )
    op.create_table(
        "local_bodies",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("jurisdiction_id", sa.UUID(), nullable=False),
        sa.Column("level", sa.String(length=16), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("short_name", sa.String(length=64), nullable=False),
        sa.Column("schedule_text", sa.Text(), nullable=True),
        sa.Column("website_url", sa.Text(), nullable=True),
        sa.Column("video_channel_url", sa.Text(), nullable=True),
        sa.Column("seat_count", sa.Integer(), nullable=True),
        sa.Column("coverage", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("seat_layer", sa.String(length=24), nullable=True),
        sa.Column("roster_source_id", sa.UUID(), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["jurisdiction_id"], ["local_jurisdictions.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["roster_source_id"], ["local_source_documents.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
    )
    op.create_index(
        op.f("ix_local_bodies_roster_source_id"), "local_bodies", ["roster_source_id"], unique=False
    )
    op.create_table(
        "local_zip_coverage",
        sa.Column("zip", sa.String(length=5), nullable=False),
        sa.Column("jurisdiction_id", sa.UUID(), nullable=False),
        sa.Column("share", sa.Float(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["jurisdiction_id"], ["local_jurisdictions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("zip", "jurisdiction_id"),
    )
    op.create_table(
        "local_meetings",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("body_id", sa.UUID(), nullable=False),
        sa.Column("external_key", sa.String(length=64), nullable=False),
        sa.Column("title_as_posted", sa.Text(), nullable=False),
        sa.Column("meeting_date", sa.Date(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("time_known", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=True),
        sa.Column("location", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("agenda_source_id", sa.UUID(), nullable=True),
        sa.Column("minutes_source_id", sa.UUID(), nullable=True),
        sa.Column("video", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("video_source_id", sa.UUID(), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["agenda_source_id"], ["local_source_documents.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["body_id"], ["local_bodies.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["minutes_source_id"], ["local_source_documents.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["video_source_id"], ["local_source_documents.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("body_id", "external_key", name="uq_local_meetings_body_key"),
    )
    op.create_index(
        op.f("ix_local_meetings_agenda_source_id"),
        "local_meetings",
        ["agenda_source_id"],
        unique=False,
    )
    op.create_index(op.f("ix_local_meetings_body_id"), "local_meetings", ["body_id"], unique=False)
    op.create_index(
        op.f("ix_local_meetings_meeting_date"), "local_meetings", ["meeting_date"], unique=False
    )
    op.create_index(
        op.f("ix_local_meetings_minutes_source_id"),
        "local_meetings",
        ["minutes_source_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_local_meetings_video_source_id"),
        "local_meetings",
        ["video_source_id"],
        unique=False,
    )
    op.create_table(
        "local_members",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("body_id", sa.UUID(), nullable=False),
        sa.Column("name_key", sa.String(length=64), nullable=False),
        sa.Column("full_name", sa.String(length=160), nullable=False),
        sa.Column("role", sa.String(length=64), nullable=True),
        sa.Column("seat_kind", sa.String(length=16), nullable=True),
        sa.Column("seat_number", sa.String(length=16), nullable=True),
        sa.Column("seat_label", sa.String(length=64), nullable=True),
        sa.Column("party", sa.String(length=16), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("source_id", sa.UUID(), nullable=True),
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
        sa.ForeignKeyConstraint(["body_id"], ["local_bodies.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["local_source_documents.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("body_id", "name_key", name="uq_local_members_body_name"),
    )
    op.create_index(op.f("ix_local_members_body_id"), "local_members", ["body_id"], unique=False)
    op.create_index(
        op.f("ix_local_members_source_id"), "local_members", ["source_id"], unique=False
    )
    op.create_table(
        "local_agenda_items",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("meeting_id", sa.UUID(), nullable=False),
        sa.Column("item_key", sa.String(length=64), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("section", sa.Text(), nullable=True),
        sa.Column("number", sa.String(length=16), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("title_as_posted", sa.Text(), nullable=False),
        sa.Column("text_as_posted", sa.Text(), nullable=True),
        sa.Column("sponsor_as_written", sa.Text(), nullable=True),
        sa.Column("case_numbers", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("money", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("location", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("plain_title", sa.Text(), nullable=True),
        sa.Column("plain_summary", sa.Text(), nullable=True),
        sa.Column("plain_method", sa.String(length=16), nullable=True),
        sa.Column("plain_model", sa.String(length=64), nullable=True),
        sa.Column("plain_input_sha", sa.String(length=64), nullable=True),
        sa.Column("plain_generated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("source_id", sa.UUID(), nullable=True),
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
        sa.ForeignKeyConstraint(["meeting_id"], ["local_meetings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["local_source_documents.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("meeting_id", "item_key", name="uq_local_items_meeting_key"),
    )
    op.create_index(
        op.f("ix_local_agenda_items_meeting_id"), "local_agenda_items", ["meeting_id"], unique=False
    )
    op.create_index(
        op.f("ix_local_agenda_items_source_id"), "local_agenda_items", ["source_id"], unique=False
    )
    op.create_table(
        "local_outcomes",
        sa.Column("item_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("vote_kind", sa.String(length=16), nullable=True),
        sa.Column("yes", sa.Integer(), nullable=True),
        sa.Column("no", sa.Integer(), nullable=True),
        sa.Column("abstain", sa.Integer(), nullable=True),
        sa.Column("absent", sa.Integer(), nullable=True),
        sa.Column("decided_on", sa.Date(), nullable=True),
        sa.Column("as_written", sa.Text(), nullable=True),
        sa.Column("source_kind", sa.String(length=16), nullable=False),
        sa.Column("source_id", sa.UUID(), nullable=True),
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
        sa.ForeignKeyConstraint(["item_id"], ["local_agenda_items.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["local_source_documents.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("item_id"),
    )
    op.create_index(
        op.f("ix_local_outcomes_source_id"), "local_outcomes", ["source_id"], unique=False
    )
    op.create_table(
        "local_roll_call_votes",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("item_id", sa.UUID(), nullable=False),
        sa.Column("member_id", sa.UUID(), nullable=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("position", sa.String(length=16), nullable=False),
        sa.Column("source_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["item_id"], ["local_agenda_items.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["member_id"], ["local_members.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["source_id"], ["local_source_documents.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("item_id", "name", name="uq_local_roll_call_item_name"),
    )
    op.create_index(
        op.f("ix_local_roll_call_votes_item_id"), "local_roll_call_votes", ["item_id"], unique=False
    )
    op.create_index(
        op.f("ix_local_roll_call_votes_member_id"),
        "local_roll_call_votes",
        ["member_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_local_roll_call_votes_source_id"),
        "local_roll_call_votes",
        ["source_id"],
        unique=False,
    )


def downgrade():
    op.drop_table("local_roll_call_votes")
    op.drop_table("local_outcomes")
    op.drop_table("local_agenda_items")
    op.drop_table("local_members")
    op.drop_table("local_meetings")
    op.drop_table("local_zip_coverage")
    op.drop_table("local_bodies")
    op.drop_table("local_jurisdictions")
    op.drop_table("local_change_log")
    op.drop_table("local_boundaries")
    op.drop_table("local_source_documents")
