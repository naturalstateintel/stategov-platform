"""bill_embeddings — pgvector index over bill titles + latest version text.

Semantic omni-search phase 1 (specs/omni-semantic-search.md). Vectors are
produced OFF-box by the Samson indexer (infrastructure/samson-indexer/) via
GET /api/internal/embeddings/pending → local GPU embed → POST
/api/internal/embeddings; this table only stores + serves them. Raw SQL DDL
(no ORM model, no pgvector python dep): every read/write goes through
explicit CAST(:param AS vector) statements in semsearch/, so no asyncpg
codec registration is needed.

`content` is the exact text that was embedded (case-normalized title or a
version-text chunk) — it feeds result snippets and change detection, and is
always derived from platform-owned data. HNSW + cosine matches the query
path (`<=>`). Requires the pgvector extension (available on Railway
Postgres 18 and the pgvector/pgvector test image).

Revision ID: 0036_bill_embeddings
Revises: 0035_interim_events
Create Date: 2026-07-06
"""
from __future__ import annotations

from alembic import op

revision = "0036_bill_embeddings"
down_revision = "0035_interim_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(
        """
        CREATE TABLE bill_embeddings (
            id BIGSERIAL PRIMARY KEY,
            bill_id UUID NOT NULL
                REFERENCES bills(id) ON DELETE CASCADE,
            -- 'title' (chunk_idx always 0) | 'version_text' (chunked)
            source VARCHAR(16) NOT NULL,
            -- LegiScan doc_id of the embedded version when source='version_text';
            -- a newer version replaces the older doc's chunks on push.
            doc_id BIGINT,
            chunk_idx INTEGER NOT NULL DEFAULT 0,
            -- Total chunks in this doc's chunking — lets the push handler prune
            -- leftover higher-idx chunks if a re-chunk shrinks the doc.
            chunk_total INTEGER NOT NULL DEFAULT 1,
            content TEXT NOT NULL,
            content_sha256 VARCHAR(64) NOT NULL,
            model VARCHAR(64) NOT NULL,
            embedding vector(1024) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_bill_embeddings_key
                UNIQUE (bill_id, model, source, chunk_idx)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_bill_embeddings_bill_id ON bill_embeddings (bill_id)"
    )
    op.execute(
        "CREATE INDEX ix_bill_embeddings_hnsw ON bill_embeddings "
        "USING hnsw (embedding vector_cosine_ops)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE bill_embeddings")
