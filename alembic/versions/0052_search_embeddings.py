"""search_embeddings — pgvector index over agenda content for global search.

specs/global-search.md. One generic table keyed by (kind, ref_id) so new
searchable record kinds need no new DDL. Kinds today:

  meeting_agenda     ref = scheduled_meetings.id   (committee + date + agenda PDF text)
  meeting_document   ref = meeting_documents.id    (label + extracted text)
  local_agenda_item  ref = local_agenda_items.id   (Docket item title + posted text)

Vectors arrive through the same Samson/Office indexer pull/push contract as
bill_embeddings (GET /api/internal/embeddings/pending → embed → POST
/api/internal/embeddings). No FK on ref_id (it points at different tables per
kind); every read JOINs the source table, so a deleted source row simply stops
matching.

`source_sha256` is the sha of the full pre-chunk source text, computed in SQL
by the pending query — the change-detection key that re-offers a record when
its agenda text, document text or posted item changes. Raw SQL DDL, same as
0036 (no pgvector python dep). Additive only.

Revision ID: 0052_search_embeddings
Revises: 0051_docket_device_seen
Create Date: 2026-10-20
"""
from __future__ import annotations

from alembic import op

revision = "0052_search_embeddings"
down_revision = "0051_docket_device_seen"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(
        """
        CREATE TABLE search_embeddings (
            id BIGSERIAL PRIMARY KEY,
            kind VARCHAR(24) NOT NULL,
            ref_id UUID NOT NULL,
            chunk_idx INTEGER NOT NULL DEFAULT 0,
            chunk_total INTEGER NOT NULL DEFAULT 1,
            content TEXT NOT NULL,
            content_sha256 VARCHAR(64) NOT NULL,
            source_sha256 VARCHAR(64) NOT NULL,
            model VARCHAR(64) NOT NULL,
            embedding vector(1024) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_search_embeddings_key
                UNIQUE (kind, ref_id, model, chunk_idx)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_search_embeddings_ref ON search_embeddings (ref_id)"
    )
    op.execute(
        "CREATE INDEX ix_search_embeddings_hnsw ON search_embeddings "
        "USING hnsw (embedding vector_cosine_ops)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE search_embeddings")
