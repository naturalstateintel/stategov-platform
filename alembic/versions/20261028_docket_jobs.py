"""docket_jobs: the Square job queue (local_jobs) and one row per source check
(local_source_checks), statewide WS4.

Additive only: two new tables. Nothing reads or writes them until the ingester
runs with DOCKET_JOB_QUEUE=1; with the flag off the 6-hour loop runs as before.

Revision ID: 20261028_docket_jobs
Revises: 20261027d_docket_photo_copies
Create Date: 2026-10-27
"""

from __future__ import annotations

from alembic import op

revision = "20261028_docket_jobs"
down_revision = "20261027d_docket_photo_copies"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE local_jobs (
            id BIGSERIAL PRIMARY KEY,
            kind VARCHAR(32) NOT NULL CHECK (kind IN (
                'check_source', 'fetch_doc', 'ocr_doc', 'extract_meeting',
                'summarize_batch', 'geocode', 'records_request_due',
                'records_followup_due'
            )),
            key VARCHAR(160) NOT NULL,
            step VARCHAR(64),
            body_id UUID REFERENCES local_bodies(id) ON DELETE CASCADE,
            source_id UUID REFERENCES local_body_sources(id) ON DELETE SET NULL,
            buckets VARCHAR(128)[] NOT NULL DEFAULT '{}',
            cadence_class VARCHAR(24),
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            status VARCHAR(16) NOT NULL DEFAULT 'queued' CHECK (status IN (
                'queued', 'running', 'done', 'failed', 'cancelled'
            )),
            priority SMALLINT NOT NULL DEFAULT 0,
            due_at TIMESTAMPTZ NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            locked_by VARCHAR(96),
            locked_at TIMESTAMPTZ,
            lease_until TIMESTAMPTZ,
            started_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ,
            outcome VARCHAR(16),
            last_error TEXT,
            result JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    # One open job per key: the scheduler inserts with ON CONFLICT DO NOTHING.
    op.execute(
        "CREATE UNIQUE INDEX uq_local_jobs_open_key ON local_jobs (key)"
        " WHERE status IN ('queued', 'running')"
    )
    op.execute(
        "CREATE INDEX ix_local_jobs_due ON local_jobs (priority DESC, due_at, id)"
        " WHERE status = 'queued'"
    )
    op.execute(
        "CREATE INDEX ix_local_jobs_running ON local_jobs (lease_until) WHERE status = 'running'"
    )
    op.execute("CREATE INDEX ix_local_jobs_key_finished ON local_jobs (key, finished_at DESC)")
    op.execute(
        """
        CREATE TABLE local_source_checks (
            id BIGSERIAL PRIMARY KEY,
            job_id BIGINT REFERENCES local_jobs(id) ON DELETE SET NULL,
            body_id UUID REFERENCES local_bodies(id) ON DELETE CASCADE,
            source_id UUID REFERENCES local_body_sources(id) ON DELETE SET NULL,
            step VARCHAR(64),
            started_at TIMESTAMPTZ NOT NULL,
            finished_at TIMESTAMPTZ NOT NULL,
            duration_ms INTEGER NOT NULL,
            outcome VARCHAR(16) NOT NULL,
            failure_class VARCHAR(32),
            http_status INTEGER,
            requests INTEGER NOT NULL DEFAULT 0,
            bytes BIGINT NOT NULL DEFAULT 0,
            not_modified INTEGER NOT NULL DEFAULT 0,
            from_cache INTEGER NOT NULL DEFAULT 0,
            status_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
            etag TEXT,
            last_modified TEXT,
            new_docs INTEGER NOT NULL DEFAULT 0,
            changed BOOLEAN NOT NULL DEFAULT false,
            note TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_local_source_checks_body ON local_source_checks (body_id, started_at DESC)"
    )
    op.execute(
        "CREATE INDEX ix_local_source_checks_source ON local_source_checks"
        " (source_id, started_at DESC)"
    )
    op.execute("CREATE INDEX ix_local_source_checks_job ON local_source_checks (job_id)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS local_source_checks")
    op.execute("DROP TABLE IF EXISTS local_jobs")
