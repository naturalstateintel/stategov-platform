"""Review baselines (amended since review) and scoped organization bill notes.

`review_requests.reviewed_version_id`, `review_requests.reviewed_amendment_count`
and the same two columns on `org_review_entries`: the bill's newest
`bill_versions.id` and its amendment count when the review was sent or saved.
The API compares them with the bill as it stands now and reports
`amended_since_review` (api/reviews.py, api/org_review.py, review_baseline.py).
NULL means no baseline was taken (rows from before this migration), and such a
review is never flagged. `reviewed_version_id` has no foreign key on purpose:
`bill_versions` is written by the ingesters, and a key would lock it here and
tie every version delete to the review tables.

`org_bill_notes.scope`: NULL is the organization's general note on a bill, as
every note was before. A value ("list-1", "client:c1", the report scope keys
of api/org_reports.py) ties the note to one watch list or client, and a report
for that scope reads it in place of the general note. The table never had a
one-note-per-bill unique key (each author keeps their own notes), so a bill
holds its general notes and any number of scoped ones without one.
"""

from alembic import op

revision = "20261202_review_note_scope"
down_revision = "20261202_bill_code_citations"
branch_labels = None
depends_on = None


# These tables are read by the live API. ALTER TABLE needs ACCESS EXCLUSIVE;
# behind a long read it would queue and block every later reader. Give up
# after a few seconds instead (the deploy fails and can be retried).
LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

BASELINE_TABLES = ("review_requests", "org_review_entries")


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    # Nullable columns with no default: metadata-only changes, safe to repeat.
    for table in BASELINE_TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS reviewed_version_id uuid")
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS reviewed_amendment_count integer")
    op.execute("ALTER TABLE org_bill_notes ADD COLUMN IF NOT EXISTS scope varchar(120)")
    # A report reads one scope's notes for its bills.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_org_bill_notes_scope "
        "ON org_bill_notes (tenant_key, scope, bill_ref) WHERE scope IS NOT NULL"
    )


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.execute("DROP INDEX IF EXISTS ix_org_bill_notes_scope")
    op.execute("ALTER TABLE org_bill_notes DROP COLUMN IF EXISTS scope")
    for table in BASELINE_TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS reviewed_amendment_count")
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS reviewed_version_id")
