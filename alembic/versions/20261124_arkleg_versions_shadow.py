"""ArkLeg bill versions, shadow mode (step 1 of 3 replacing LegiScan for AR text).

bill_versions gains its provenance:
- `source`: who wrote the row. Existing rows are LegiScan's ('legiscan'), except
  the ArkLeg PDF fallback rows (doc_id in [9e12, 1e13), workers/arkleg_bill_pdf),
  which become 'arkleg_pdf_fallback'. The server default stays 'legiscan'
  because the LegiScan ingesters do not name the column.
- `source_key`: the canonical ArkLeg archive path of an ArkLeg-sourced version,
  e.g. /Bills/2025R/Public/HB1150/HB1150_011620250903.pdf. NULL for LegiScan.
- `sequence`: 1 = Original, 2 = V2 ... (NULL for Chaptered and LegiScan rows).
  Unique on (bill_id, source_key) where source_key is set.

`bill_versions_arkleg_doc_id_seq` hands out doc_ids for ArkLeg versions at
cutover. It starts at 10_000_000_000 (LegiScan ids are ~3.5 million) and stops
below the fallback range at 9e12, all JavaScript-safe integers. Nothing draws
from it in this step.

`bill_versions_shadow` is what the ArkLeg versions ingester
(workers/arkleg_versions_ingester) writes while LegiScan still feeds the API;
the diff report compares the two. `arkleg_version_folders` keeps one row per
ArkLeg bill folder: the listing fingerprint that lets a pass skip an unchanged
folder, and the last PreviousVersions cross-check. `worker_leases` keeps
version text and summaries to one process at a time.

Nothing existing is rewritten except the `source` backfill of fallback rows.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261124_arkleg_versions_shadow"
down_revision = "20261123_org_email_layouts"
branch_labels = None
depends_on = None

FALLBACK_BASE = 9_000_000_000_000
FALLBACK_TOP = 10_000_000_000_000


# bill_versions is read by the live API. ALTER TABLE needs ACCESS EXCLUSIVE;
# behind a long read it would queue and block every later reader. Give up
# after a few seconds instead (the deploy fails and can be retried).
LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    # A constant server default is a metadata-only change in Postgres 11+, so
    # this does not rewrite the table.
    op.add_column(
        "bill_versions",
        sa.Column("source", sa.String(32), nullable=False, server_default="legiscan"),
    )
    op.add_column("bill_versions", sa.Column("source_key", sa.Text(), nullable=True))
    op.add_column("bill_versions", sa.Column("sequence", sa.Integer(), nullable=True))
    # Cheap: an index range scan on uq_bill_versions_doc_id over the few
    # fallback rows.
    op.execute(
        sa.text(
            "UPDATE bill_versions SET source = 'arkleg_pdf_fallback' "
            "WHERE doc_id >= :base AND doc_id < :top"
        ).bindparams(base=FALLBACK_BASE, top=FALLBACK_TOP)
    )
    op.create_index(
        "uq_bill_versions_bill_source_key",
        "bill_versions",
        ["bill_id", "source_key"],
        unique=True,
        postgresql_where=sa.text("source_key IS NOT NULL"),
    )
    op.execute(
        "CREATE SEQUENCE bill_versions_arkleg_doc_id_seq AS bigint "
        "START WITH 10000000000 MINVALUE 10000000000 MAXVALUE 8999999999999 NO CYCLE"
    )

    op.create_table(
        "bill_versions_shadow",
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
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=True),
        sa.Column("version_label", sa.String(64), nullable=False),
        sa.Column("filed_date", sa.Date(), nullable=True),
        sa.Column("filed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pdf_url", sa.Text(), nullable=False),
        # Set at cutover: the LegiScan doc_id a matched row keeps, or a new one
        # from bill_versions_arkleg_doc_id_seq. NULL while in shadow.
        sa.Column("doc_id", sa.BigInteger(), nullable=True),
        sa.Column("file_size", sa.BigInteger(), nullable=True),
        sa.Column("file_modified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        # False once the file is gone from its folder listing. The row stays.
        sa.Column("listed", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.UniqueConstraint("bill_id", "source_key", name="uq_bill_versions_shadow_bill_key"),
        sa.CheckConstraint("kind IN ('bill', 'act')", name="ck_bill_versions_shadow_kind"),
    )

    op.create_table(
        "arkleg_version_folders",
        sa.Column("session_code", sa.String(16), nullable=False),
        sa.Column("bill_number", sa.String(16), nullable=False),
        sa.Column(
            "bill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bills.id", ondelete="CASCADE"),
            nullable=True,
        ),
        # The folder's modify time in its parent's listing: a cheap "something
        # was added" signal. A re-posted file does not move it; the listing
        # fingerprint below does.
        sa.Column("folder_modified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("listing_sha256", sa.String(64), nullable=True),
        sa.Column("version_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        # Last successful listing, and last listing attempt (failed or not).
        # A pass lists least recently attempted first, so a folder that keeps
        # failing rotates behind the others instead of using up the cap.
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("crosscheck_status", sa.String(16), nullable=True),
        sa.Column("crosscheck_note", sa.Text(), nullable=True),
        sa.Column("crosscheck_at", sa.DateTime(timezone=True), nullable=True),
        # Failed fetches in a row, and when to try again (backoff).
        sa.Column("crosscheck_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("crosscheck_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("session_code", "bill_number", name="pk_arkleg_version_folders"),
    )
    op.create_index("ix_arkleg_version_folders_bill_id", "arkleg_version_folders", ["bill_id"])

    # A lease per background job that must not run in two processes at once
    # (workers/followup_lock.py): short transactions only, never a held
    # connection. A holder renews before each work item; an expired lease
    # can be taken by anyone.
    op.create_table(
        "worker_leases",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("owner", sa.String(128), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.drop_table("worker_leases")
    op.drop_index("ix_arkleg_version_folders_bill_id", table_name="arkleg_version_folders")
    op.drop_table("arkleg_version_folders")
    op.drop_table("bill_versions_shadow")
    op.execute("DROP SEQUENCE bill_versions_arkleg_doc_id_seq")
    op.drop_index("uq_bill_versions_bill_source_key", table_name="bill_versions")
    op.drop_column("bill_versions", "sequence")
    op.drop_column("bill_versions", "source_key")
    op.drop_column("bill_versions", "source")
