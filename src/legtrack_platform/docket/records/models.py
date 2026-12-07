"""Records-request desk tables, schema ``docket_records`` (migration 20261026_ws9_records).

Desk working state, not public fact. No route reads these yet. Custodian rows
carry internal notes and person names; public provenance only ever names the
office (``office_title``, ``provided_by``).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...db import Base
from ...models import _created_at, _updated_at, _uuid_pk

SCHEMA = "docket_records"

# Request lifecycle. "overdue" is never stored; freshness.py derives it.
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
# Sent and not yet answered.
OPEN_STATES = ("sent", "acknowledged")
# Not yet sent: the text may still change, and a change voids approval.
UNSENT_STATES = ("drafted", "in_batch", "approved")


class RecordsCustodian(Base):
    __tablename__ = "custodians"
    __table_args__ = ({"schema": SCHEMA},)

    id: Mapped[uuid.UUID] = _uuid_pk()
    office_title: Mapped[str] = mapped_column(String(160), nullable=False)
    person_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    salutation: Mapped[str | None] = mapped_column(String(80), nullable=True)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    mailing_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    preferred_channel: Mapped[str | None] = mapped_column(String(16), nullable=True)
    portal_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    contact_source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    relationship_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="unknown", server_default="unknown"
    )
    last_contact_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    do_not_contact: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    do_not_contact_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class RecordsBodyCustodian(Base):
    __tablename__ = "body_custodians"
    __table_args__ = ({"schema": SCHEMA},)

    body_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_bodies.id", ondelete="RESTRICT"), primary_key=True
    )
    custodian_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{SCHEMA}.custodians.id", ondelete="CASCADE"), primary_key=True
    )
    record_kinds: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    tier: Mapped[str | None] = mapped_column(String(1), nullable=True)
    record_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    created_at: Mapped[datetime] = _created_at()


class RecordsBatch(Base):
    __tablename__ = "batches"
    __table_args__ = ({"schema": SCHEMA},)

    id: Mapped[uuid.UUID] = _uuid_pk()
    label: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # open | approved | closed
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="open", server_default="open"
    )
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    sheet_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class RecordsRequest(Base):
    __tablename__ = "requests"
    __table_args__ = ({"schema": SCHEMA},)

    id: Mapped[uuid.UUID] = _uuid_pk()
    body_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_bodies.id", ondelete="RESTRICT"), nullable=False
    )
    custodian_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{SCHEMA}.custodians.id", ondelete="RESTRICT"), nullable=False
    )
    template: Mapped[str] = mapped_column(String(2), nullable=False)
    tier: Mapped[str | None] = mapped_column(String(1), nullable=True)
    parent_request_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{SCHEMA}.requests.id", ondelete="SET NULL"), nullable=True
    )
    records_described: Mapped[str | None] = mapped_column(Text, nullable=True)
    meeting_dates: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    coverage_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    coverage_through: Mapped[date | None] = mapped_column(Date, nullable=True)
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="drafted", server_default="drafted"
    )
    to_address: Mapped[str | None] = mapped_column(String(254), nullable=True)
    subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    text_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    missing_fields: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    requester: Mapped[str | None] = mapped_column(Text, nullable=True)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{SCHEMA}.batches.id", ondelete="SET NULL"), nullable=True
    )
    drafted_at: Mapped[datetime] = _created_at()
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sending_mailbox: Mapped[str | None] = mapped_column(String(254), nullable=True)
    gmail_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    gmail_thread_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    response_due_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    escalation_step: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    next_follow_up_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    outcome_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class RecordsRequestEvent(Base):
    __tablename__ = "request_events"
    __table_args__ = ({"schema": SCHEMA},)

    id: Mapped[uuid.UUID] = _uuid_pk()
    # Append order within a request (``at`` is shared inside a transaction).
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=False), nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{SCHEMA}.requests.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    actor: Mapped[str] = mapped_column(String(80), nullable=False)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    gmail_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    at: Mapped[datetime] = _created_at()


class RecordsReceivedDocument(Base):
    __tablename__ = "received_documents"
    __table_args__ = ({"schema": SCHEMA},)

    id: Mapped[uuid.UUID] = _uuid_pk()
    request_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{SCHEMA}.requests.id", ondelete="SET NULL"), nullable=True
    )
    custodian_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{SCHEMA}.custodians.id", ondelete="SET NULL"), nullable=True
    )
    gmail_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    from_address: Mapped[str | None] = mapped_column(String(254), nullable=True)
    filename_as_sent: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(120), nullable=True)
    bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    archive_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ocr_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    matched_meeting_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    matched_meeting_kind: Mapped[str | None] = mapped_column(String(24), nullable=True)
    doc_class: Mapped[str | None] = mapped_column(String(16), nullable=True)
    provided_by: Mapped[str | None] = mapped_column(String(160), nullable=True)
    received_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{SCHEMA}.received_documents.id", ondelete="SET NULL"), nullable=True
    )
    privacy_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unscreened", server_default="unscreened"
    )
    privacy_hits: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    review_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("local_source_documents.id", ondelete="SET NULL"), nullable=True
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()
