"""Records-request desk tables (Square statewide WS9, dark).

The desk asks clerks for the minutes and journals a body does not post online
(the Pope County pattern). These tables hold the desk's working state:
custodians, the requests themselves, an append-only event log per request, the
hash-locked batches Tal reviews, and every document a clerk sends back.

None of it is read by any route yet. It lives in its own schema,
``docket_records``, apart from the public ``local_*`` tables, for two reasons:
custodian rows carry internal notes and person names that must never reach a
public payload, and the WS0 golden export copies every ``public.local_*``
table into the repo's test fixtures, which this data must stay out of.

Additive only: one new schema, six new tables. Nothing existing changes.
See docs/docket-records-desk.md.

Revision ID: 20261026_ws9_records
Revises: 20261026_docket_health
Create Date: 2026-10-26
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261026_ws9_records"
down_revision = "20261026_docket_health"
branch_labels = None
depends_on = None

S = "docket_records"

REQUEST_STATES = (
    "drafted",
    "in_batch",
    "approved",
    "sent",
    "acknowledged",
    "fulfilled",
    "partial",
    "not_yet_approved",
    "no_records",
    "denied",
    "withdrawn",
    "closed",
)
TEMPLATES = ("T1", "T2", "T3", "T4", "T5", "T6", "T7")


def _ts(name: str, nullable: bool = False) -> sa.Column:
    if nullable:
        return sa.Column(name, sa.DateTime(timezone=True), nullable=True)
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def _jsonb(name: str, default: str) -> sa.Column:
    return sa.Column(
        name,
        postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text(f"'{default}'::jsonb"),
        nullable=False,
    )


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade():
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {S}")

    op.create_table(
        "custodians",
        sa.Column("id", sa.UUID(), nullable=False),
        # The office, which is what public provenance names ("Pope County Clerk").
        sa.Column("office_title", sa.String(length=160), nullable=False),
        # Internal only. Never in a public payload.
        sa.Column("person_name", sa.String(length=160), nullable=True),
        # How the email greets them ("Ms. Ennis"); null greets with "Hello,".
        sa.Column("salutation", sa.String(length=80), nullable=True),
        sa.Column("email", sa.String(length=254), nullable=True),
        sa.Column("phone", sa.String(length=40), nullable=True),
        sa.Column("mailing_address", sa.Text(), nullable=True),
        # email | portal | phone | mail | in_person
        sa.Column("preferred_channel", sa.String(length=16), nullable=True),
        sa.Column("portal_url", sa.Text(), nullable=True),
        # Where the contact details were read (county page, directory).
        sa.Column("contact_source_url", sa.Text(), nullable=True),
        # unknown | introduced | responsive | on_distribution_list |
        # posts_online | unresponsive | declined
        sa.Column(
            "relationship_status",
            sa.String(length=24),
            server_default=sa.text("'unknown'"),
            nullable=False,
        ),
        _ts("last_contact_at", nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("do_not_contact", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("do_not_contact_reason", sa.Text(), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id"),
        schema=S,
    )

    # Which office keeps which body's records. One county clerk often serves
    # the quorum court and other county boards.
    op.create_table(
        "body_custodians",
        sa.Column("body_id", sa.UUID(), nullable=False),
        sa.Column("custodian_id", sa.UUID(), nullable=False),
        # [minutes, agenda, recording, roster, ...]
        _jsonb("record_kinds", "[]"),
        # A (monthly) | B (quarterly) | C (on demand)
        sa.Column("tier", sa.String(length=1), nullable=True),
        # Plain words for the record as the office names it
        # ("Journal of Proceedings", "minutes").
        sa.Column("record_name", sa.String(length=80), nullable=True),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        _ts("created_at"),
        sa.ForeignKeyConstraint(["body_id"], ["local_bodies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["custodian_id"], [f"{S}.custodians.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("body_id", "custodian_id"),
        sa.CheckConstraint(
            "tier IS NULL OR tier IN ('A', 'B', 'C')", name="ck_body_custodians_tier"
        ),
        schema=S,
    )

    op.create_table(
        "batches",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("label", sa.String(length=80), nullable=True),
        # open | approved | closed
        sa.Column("state", sa.String(length=16), server_default=sa.text("'open'"), nullable=False),
        # sha256 over every member's (request id, text sha256), see records/lock.py.
        sa.Column("content_sha256", sa.String(length=64), nullable=True),
        # The hash Tal approved. Any later edit makes content_sha256 differ.
        sa.Column("approved_sha256", sa.String(length=64), nullable=True),
        _ts("approved_at", nullable=True),
        sa.Column("approved_by", sa.String(length=80), nullable=True),
        sa.Column("sheet_path", sa.Text(), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("state IN ('open', 'approved', 'closed')", name="ck_batches_state"),
        schema=S,
    )

    op.create_table(
        "requests",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("body_id", sa.UUID(), nullable=False),
        sa.Column("custodian_id", sa.UUID(), nullable=False),
        sa.Column("template", sa.String(length=2), nullable=False),
        sa.Column("tier", sa.String(length=1), nullable=True),
        # A follow-up (T3, T4) or thank-you (T5) points at the request it is about.
        sa.Column("parent_request_id", sa.UUID(), nullable=True),
        sa.Column("records_described", sa.Text(), nullable=True),
        # ISO dates of the meetings asked for, when known.
        _jsonb("meeting_dates", "[]"),
        # The period the request asks for. coverage_through drives freshness
        # for records-fed bodies (records/freshness.py, critic finding 12).
        sa.Column("coverage_from", sa.Date(), nullable=True),
        sa.Column("coverage_through", sa.Date(), nullable=True),
        sa.Column(
            "state", sa.String(length=16), server_default=sa.text("'drafted'"), nullable=False
        ),
        # The rendered message, exactly as reviewed. text_sha256 is over
        # "To: ...\nSubject: ...\n\n<body>" (records/lock.py).
        sa.Column("to_address", sa.String(length=254), nullable=True),
        sa.Column("subject", sa.Text(), nullable=True),
        sa.Column("body_text", sa.Text(), nullable=True),
        sa.Column("text_sha256", sa.String(length=64), nullable=True),
        # Template fields the render could not fill. Non-empty = not ready.
        _jsonb("missing_fields", "[]"),
        # The requester identity used for this request, as rendered.
        sa.Column("requester", sa.Text(), nullable=True),
        sa.Column("batch_id", sa.UUID(), nullable=True),
        _ts("drafted_at"),
        _ts("approved_at", nullable=True),
        sa.Column("approved_by", sa.String(length=80), nullable=True),
        _ts("sent_at", nullable=True),
        sa.Column("sending_mailbox", sa.String(length=254), nullable=True),
        sa.Column("gmail_message_id", sa.String(length=64), nullable=True),
        sa.Column("gmail_thread_id", sa.String(length=64), nullable=True),
        # Sent date plus 3 working days (Ark. Code Ann. 25-19-105(e)).
        sa.Column("response_due_on", sa.Date(), nullable=True),
        _ts("responded_at", nullable=True),
        # 0 none, 1 nudge (T3), 2 second follow-up (T4), 3 phone task, 4 letter.
        sa.Column("escalation_step", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_follow_up_on", sa.Date(), nullable=True),
        sa.Column("outcome_note", sa.Text(), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.ForeignKeyConstraint(["body_id"], ["local_bodies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["custodian_id"], [f"{S}.custodians.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["parent_request_id"], [f"{S}.requests.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["batch_id"], [f"{S}.batches.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(_in("state", REQUEST_STATES), name="ck_requests_state"),
        sa.CheckConstraint(_in("template", TEMPLATES), name="ck_requests_template"),
        sa.CheckConstraint("tier IS NULL OR tier IN ('A', 'B', 'C')", name="ck_requests_tier"),
        sa.CheckConstraint(
            "coverage_from IS NULL OR coverage_through IS NULL OR coverage_from <= coverage_through",
            name="ck_requests_coverage_order",
        ),
        schema=S,
    )
    op.create_index("ix_records_requests_body", "requests", ["body_id"], schema=S)
    op.create_index("ix_records_requests_state", "requests", ["state"], schema=S)
    op.create_index("ix_records_requests_batch", "requests", ["batch_id"], schema=S)
    op.create_index("ix_records_requests_thread", "requests", ["gmail_thread_id"], schema=S)

    # Append-only: one row for everything that happens to a request (repo
    # reconciliation policy). Nothing updates or deletes these rows.
    op.create_table(
        "request_events",
        sa.Column("id", sa.UUID(), nullable=False),
        # Append order. ``at`` is the transaction time, so several events
        # written in one transaction share it; ``seq`` keeps their order.
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("request_id", sa.UUID(), nullable=False),
        # drafted | edited | batched | approved | approval_voided | sent |
        # sent_text_differs | reply_received | acknowledged | fulfilled |
        # partial | not_yet_approved | no_records | denied | follow_up_due |
        # phone_task | letter_task | withdrawn | closed | note
        sa.Column("kind", sa.String(length=24), nullable=False),
        # system | tal | a helper's name
        sa.Column("actor", sa.String(length=80), nullable=False),
        _jsonb("detail", "{}"),
        sa.Column("gmail_message_id", sa.String(length=64), nullable=True),
        _ts("at"),
        sa.ForeignKeyConstraint(["request_id"], [f"{S}.requests.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        schema=S,
    )
    op.create_index("ix_records_events_request", "request_events", ["request_id", "seq"], schema=S)

    # Every attachment or link a reply carried. Private until the privacy
    # screen clears it (docs/docket-records-desk.md, critic finding 13).
    op.create_table(
        "received_documents",
        sa.Column("id", sa.UUID(), nullable=False),
        # Null for unsolicited sends from a clerk's distribution list.
        sa.Column("request_id", sa.UUID(), nullable=True),
        sa.Column("custodian_id", sa.UUID(), nullable=True),
        sa.Column("gmail_message_id", sa.String(length=64), nullable=True),
        _ts("received_at", nullable=True),
        sa.Column("from_address", sa.String(length=254), nullable=True),
        sa.Column("filename_as_sent", sa.Text(), nullable=True),
        sa.Column("content_type", sa.String(length=120), nullable=True),
        sa.Column("bytes", sa.BigInteger(), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        # Private archive key (WS5 bucket). Never a public URL by itself.
        sa.Column("archive_key", sa.Text(), nullable=True),
        sa.Column("page_count", sa.Integer(), nullable=True),
        # pending | done | failed | not_needed
        sa.Column("ocr_status", sa.String(length=16), nullable=True),
        # Read from the document's printed date, never from the filename.
        sa.Column("matched_meeting_date", sa.Date(), nullable=True),
        sa.Column("matched_meeting_kind", sa.String(length=24), nullable=True),
        # agenda | minutes | journal | ordinance | other (claims lists,
        # payroll, personnel, anything unrecognised)
        sa.Column("doc_class", sa.String(length=16), nullable=True),
        # Office name for public provenance ("Pope County Clerk").
        sa.Column("provided_by", sa.String(length=160), nullable=True),
        sa.Column("received_on", sa.Date(), nullable=True),
        sa.Column("superseded_by", sa.UUID(), nullable=True),
        # unscreened | held | cleared | private
        sa.Column(
            "privacy_status",
            sa.String(length=16),
            server_default=sa.text("'unscreened'"),
            nullable=False,
        ),
        _jsonb("privacy_hits", "[]"),
        # pending | approved | rejected
        sa.Column("review_status", sa.String(length=16), nullable=True),
        sa.Column("reviewed_by", sa.String(length=80), nullable=True),
        _ts("reviewed_at", nullable=True),
        # The public copy, once published.
        sa.Column("source_document_id", sa.UUID(), nullable=True),
        _ts("published_at", nullable=True),
        _ts("created_at"),
        sa.ForeignKeyConstraint(["request_id"], [f"{S}.requests.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["custodian_id"], [f"{S}.custodians.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["superseded_by"], [f"{S}.received_documents.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["source_document_id"], ["local_source_documents.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("gmail_message_id", "sha256", name="uq_received_message_sha"),
        sa.CheckConstraint(
            "privacy_status IN ('unscreened', 'held', 'cleared', 'private')",
            name="ck_received_privacy_status",
        ),
        # Nothing is published until the screen has cleared it.
        sa.CheckConstraint(
            "published_at IS NULL OR privacy_status = 'cleared'",
            name="ck_received_published_cleared",
        ),
        schema=S,
    )
    op.create_index("ix_records_received_request", "received_documents", ["request_id"], schema=S)
    op.create_index("ix_records_received_sha", "received_documents", ["sha256"], schema=S)


def downgrade():
    for table in (
        "received_documents",
        "request_events",
        "requests",
        "batches",
        "body_custodians",
        "custodians",
    ):
        op.drop_table(table, schema=S)
    op.execute(f"DROP SCHEMA IF EXISTS {S}")
