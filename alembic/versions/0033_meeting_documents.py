"""meeting_documents — committee-hearing attachments (exhibits, letters,
reports, draft minutes) from the ArkLeg calendar's attachments modal.

Rows are inserted link-first at calendar discovery (extract_status
'pending'); a separate ingester pass downloads each PDF, archives the
bytes to object storage, and extracts text — mirroring
bill_version_texts. Non-PDF attachments stay 'skipped'. Unique on
(meeting_id, url): the natural key is stable across polls, so this
table upserts (unlike committee_agendas' DELETE+INSERT).

Revision ID: 0033_meeting_documents
Revises: 0032_agenda_text
Create Date: 2026-07-06
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0033_meeting_documents"
down_revision = "0032_agenda_text"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "meeting_documents",
        sa.Column(
            "id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "meeting_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column("url", sa.Text, nullable=False),
        sa.Column("file_type", sa.String(16), nullable=True),
        sa.Column(
            "item_order", sa.Integer, nullable=False, server_default="0"
        ),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pdf_sha256", sa.String(64), nullable=True),
        sa.Column("object_key", sa.Text, nullable=True),
        sa.Column(
            "text_content", sa.Text, nullable=False, server_default=""
        ),
        sa.Column(
            "char_count", sa.Integer, nullable=False, server_default="0"
        ),
        sa.Column(
            "extract_status",
            sa.String(16),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("extractor", sa.String(32), nullable=True),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_unique_constraint(
        "uq_meeting_documents_meeting_url",
        "meeting_documents",
        ["meeting_id", "url"],
    )
    op.create_index(
        "ix_meeting_documents_meeting_id", "meeting_documents", ["meeting_id"]
    )
    op.create_index(
        "ix_meeting_documents_extract_status",
        "meeting_documents",
        ["extract_status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_meeting_documents_extract_status", table_name="meeting_documents"
    )
    op.drop_index(
        "ix_meeting_documents_meeting_id", table_name="meeting_documents"
    )
    op.drop_constraint(
        "uq_meeting_documents_meeting_url", "meeting_documents", type_="unique"
    )
    op.drop_table("meeting_documents")
