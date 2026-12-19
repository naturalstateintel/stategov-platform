"""Canonical platform schema.

Phase 1 covers AR. Tables here are owned by the platform; modules read
them but never write to them. Entity resolution (`entities` /
`entity_aliases`) is baked in from day one — see `docs/v1-lessons.md`.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

# Email cadence lives on two tables (users + tenant_watch_settings) and in two
# request schemas, so the allowed values are named once here. String(16) + a
# named CHECK constraint per table, never a native PG enum.
EmailCadence = Literal["immediate", "daily", "weekly"]


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _created_at() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


def _updated_at() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


def _jurisdiction() -> Mapped[str]:
    """Two-letter state scope (e.g. 'AR', 'MS').

    Default 'AR' so legacy rows + the AR ingester need no change. The global
    unique keys (session code, member id, meeting id) are composited on this so
    a second state's data can't collide. A non-AR ingester must set it
    explicitly. See migration 0025_jurisdiction_decouple.
    """
    return mapped_column(
        String(8), nullable=False, default="AR", server_default="AR", index=True
    )


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


class Session(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        UniqueConstraint(
            "jurisdiction", "code", name="uq_sessions_jurisdiction_code"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    jurisdiction: Mapped[str] = _jurisdiction()
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    session_type: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    start_date: Mapped[datetime | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[datetime | None] = mapped_column(Date, nullable=True)
    # Where start_date/end_date come from (an arkleg.state.ar.us citation).
    dates_source: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    bills: Mapped[list[Bill]] = relationship(back_populates="session")
    committees: Mapped[list[Committee]] = relationship(back_populates="session")


# ---------------------------------------------------------------------------
# Legislators
# ---------------------------------------------------------------------------


class Legislator(Base):
    __tablename__ = "legislators"
    __table_args__ = (
        UniqueConstraint(
            "jurisdiction",
            "arkleg_member_id",
            name="uq_legislators_jurisdiction_member",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    jurisdiction: Mapped[str] = _jurisdiction()
    arkleg_member_id: Mapped[str] = mapped_column(String(32), nullable=False)
    first_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    full_name: Mapped[str] = mapped_column(String(256), nullable=False)
    chamber: Mapped[str | None] = mapped_column(String(8), nullable=True)
    party: Mapped[str | None] = mapped_column(String(8), nullable=True)
    district: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # ArkLeg's short "Sponsor Name" (e.g. "J. Dismang") — join key from
    # BillSponsors.txt back to a member. Indexed so lookups on parse are cheap.
    sponsor_name: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )
    # Raw title from ArkLeg LegislativeMembers.txt (e.g. "Representative",
    # "Representative-Elect", "Senator", "Senator-Elect").
    member_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Deterministic roster membership: seated | elect | former.
    roster_status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="seated", default="seated", index=True
    )
    last_seen_in_roster_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    sponsorships: Mapped[list[BillSponsor]] = relationship(
        back_populates="legislator"
    )


# ---------------------------------------------------------------------------
# Bills + related
# ---------------------------------------------------------------------------


class Bill(Base):
    __tablename__ = "bills"
    __table_args__ = (
        UniqueConstraint("session_id", "bill_id", name="uq_bills_session_billid"),
        Index("ix_bills_subjects", "subjects", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    bill_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    chamber: Mapped[str] = mapped_column(String(8), nullable=False)
    bill_type: Mapped[str] = mapped_column(String(8), nullable=False)
    bill_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    subtitle: Mapped[str | None] = mapped_column(Text, nullable=True)
    plain_caption: Mapped[str | None] = mapped_column(String(200), nullable=True)
    subjects: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    # Stores the latest bill_action description verbatim (refreshed by the
    # ingester). Long enough that VARCHAR doesn't make sense — use TEXT.
    status: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Coarse procedural state, derived from action history each poll. One of:
    #   pending | enacted | vetoed | died_in_committee | died_at_sine_die
    #   | withdrawn
    # See _refresh_bill_disposition() for the keyword rules. Stakeholder
    # panel asked for "the reason, not a tombstone emoji" — the structured
    # field lets the UI render a clear badge AND lets future modules
    # (graveyard view, successor linkage) filter cheaply.
    disposition: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", server_default="pending"
    )
    introduced_date: Mapped[datetime | None] = mapped_column(Date, nullable=True)
    last_action_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    current_committee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("committees.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The raw BillSponsors.txt sponsor string when it is NOT an individual
    # member (committee-filed bills: "House Management", "Joint Budget
    # Committee"). NULL when the bill has member sponsors. Clients resolve
    # it to a committee via /api/committees/resolve-alias.
    filed_by: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    session: Mapped[Session] = relationship(back_populates="bills")
    actions: Mapped[list[BillAction]] = relationship(
        back_populates="bill", cascade="all, delete-orphan"
    )
    sponsors: Mapped[list[BillSponsor]] = relationship(
        back_populates="bill", cascade="all, delete-orphan"
    )
    amendments: Mapped[list[Amendment]] = relationship(
        back_populates="bill", cascade="all, delete-orphan"
    )
    fiscal_impacts: Mapped[list[BillFiscalImpact]] = relationship(
        back_populates="bill", cascade="all, delete-orphan"
    )
    versions: Mapped[list[BillVersion]] = relationship(
        back_populates="bill", cascade="all, delete-orphan"
    )


class BillAction(Base):
    __tablename__ = "bill_actions"
    __table_args__ = (
        UniqueConstraint(
            "bill_id", "action_date", "sequence", name="uq_bill_actions_natural"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    bill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    action_date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    chamber: Mapped[str | None] = mapped_column(String(8), nullable=True)
    action_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    action_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # RCS number from ChamberActions.txt col 8. Set on actions that
    # produced a recorded floor vote; the vote ingester uses it to
    # discover work. Voice votes ("Sounding of the Ballot") may still
    # carry an RCS — the vote ingester filters those by description.
    arkleg_rcs: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # clean | quarantined | suppressed | approved (workers/blr_validator.py).
    # Only clean and approved rows feed rollups, timelines and alerts.
    validation_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="clean", server_default="clean"
    )
    created_at: Mapped[datetime] = _created_at()

    bill: Mapped[Bill] = relationship(back_populates="actions")


class BillActionImportBaseline(Base):
    """Recovery provenance and durable suppression, independent of action refresh."""
    __tablename__ = "bill_action_import_baselines"

    # Deliberately not a cascading FK: full refresh preserves action UUIDs.
    action_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_uri: Mapped[str] = mapped_column(Text, nullable=False)
    imported_at: Mapped[datetime] = _created_at()


class BillSponsor(Base):
    __tablename__ = "bill_sponsors"
    __table_args__ = (
        UniqueConstraint("bill_id", "legislator_id", name="uq_bill_sponsors_natural"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    bill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    legislator_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("legislators.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sponsor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = _created_at()

    bill: Mapped[Bill] = relationship(back_populates="sponsors")
    legislator: Mapped[Legislator] = relationship(back_populates="sponsorships")


class Amendment(Base):
    __tablename__ = "amendments"
    __table_args__ = (
        # ArkLeg numbers amendments per chamber (a bill can have both House
        # Amendment 1 and Senate Amendment 1), so the chamber is part of the
        # identity. Migration 20261028b.
        UniqueConstraint(
            "bill_id",
            "chamber",
            "amendment_number",
            name="uq_amendments_natural",
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    bill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    amendment_number: Mapped[str] = mapped_column(String(32), nullable=False)
    chamber: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # Derived from bill actions in `_refresh_amendment_status` each poll.
    # One of: filed | recommended | adopted | rejected | withdrawn. `filed` is
    # the default for any amendment whose actions don't yet name it.
    # `recommended` = a committee reported the bill "do pass as amended"; the
    # chamber has not adopted the amendment yet.
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="filed", server_default="filed", index=True
    )
    filed_date: Mapped[datetime | None] = mapped_column(Date, nullable=True)
    pdf_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = _created_at()

    bill: Mapped[Bill] = relationship(back_populates="amendments")
    text: Mapped[AmendmentText | None] = relationship(
        back_populates="amendment",
        uselist=False,
        passive_deletes=True,
    )


class AmendmentText(Base):
    """Extracted full text of a filed amendment for in-app reading.

    One row per `amendments` row (1:1). Raw PDF bytes are archived to object
    storage under `amendments/{amendment_id}/{sha256}.pdf`; extracted plain
    text lives here so the amendment-text API serves without touching S3.
    Populated by `workers/amendment_text_ingester`.
    """

    __tablename__ = "amendment_texts"
    __table_args__ = (
        UniqueConstraint("amendment_id", name="uq_amendment_texts_amendment"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    amendment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("amendments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    pdf_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    object_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    text_content: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 'pending' | 'ok' | 'empty' | 'error'
    extract_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending", index=True
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    extracted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    amendment: Mapped[Amendment] = relationship(back_populates="text")


class BillFiscalImpact(Base):
    __tablename__ = "bill_fiscal_impacts"
    __table_args__ = (
        UniqueConstraint("bill_id", "source_key", name="uq_bill_fiscal_impacts_source"),
        CheckConstraint("pdf_url LIKE 'https://arkleg.state.ar.us/%'", name="ck_bill_fiscal_impacts_url"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, server_default=text("gen_random_uuid()"))
    bill_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bills.id", ondelete="CASCADE"), index=True)
    source_key: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    agency: Mapped[str | None] = mapped_column(Text)
    posted_at: Mapped[date | None] = mapped_column(Date)
    cost_summary: Mapped[str | None] = mapped_column(Text)
    pdf_url: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str | None] = mapped_column(Text)
    extracted_text: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    bill: Mapped[Bill] = relationship(back_populates="fiscal_impacts")


class BillVersion(Base):
    """One row per published version of a bill (Introduced, Engrossed, Enrolled…).

    Populated by the LegiScan version ingester (`workers/legiscan_versions_ingester`)
    from each bill's `texts[]`. We store version METADATA + the official ArkLeg
    PDF link, not the document body. `doc_id` (LegiScan's stable per-document id)
    is the natural key — a bill can have two texts of the same `version_label`
    (e.g. engrossed in both chambers), so version_label is NOT unique.

    The `version_added` alert emitter fires for each new row a watcher's tracked
    bill gains.
    """

    __tablename__ = "bill_versions"
    __table_args__ = (
        UniqueConstraint("doc_id", name="uq_bill_versions_doc_id"),
        Index(
            "uq_bill_versions_bill_source_key",
            "bill_id",
            "source_key",
            unique=True,
            postgresql_where=text("source_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    bill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # LegiScan doc_id — the stable per-document key + upsert anchor. Nullable so
    # a future non-LegiScan source without one stays valid (Postgres unique
    # permits multiple NULLs).
    doc_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    version_label: Mapped[str] = mapped_column(String(64), nullable=False)
    pdf_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    filed_date: Mapped[datetime | None] = mapped_column(Date, nullable=True)
    # Who wrote the row: 'legiscan' (the server default, which the LegiScan
    # ingesters rely on), 'arkleg' or 'arkleg_pdf_fallback'.
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="legiscan"
    )
    # ArkLeg rows only: the canonical archive path (version_identity form,
    # e.g. /Bills/2025R/Public/HB1150/HB1150_011620250903.pdf) and the version
    # ordinal (1 = Original, 2 = V2 ...; NULL for Chaptered).
    source_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = _created_at()

    bill: Mapped[Bill] = relationship(back_populates="versions")


# doc_ids for ArkLeg-sourced bill_versions rows, drawn at cutover. Above every
# LegiScan doc_id, below the arkleg_bill_pdf fallback range, JS-safe.
ARKLEG_DOC_ID_SEQUENCE = "bill_versions_arkleg_doc_id_seq"


class BillVersionShadow(Base):
    """An ArkLeg bill version seen on the FTP archive, written in shadow mode.

    The ArkLeg versions ingester (`workers/arkleg_versions_ingester`) fills this
    while LegiScan still feeds `bill_versions`; nothing the API serves reads it.
    Rows are never deleted: a file that leaves the archive keeps its row,
    `listed` false and an old `last_seen_at`.
    """

    __tablename__ = "bill_versions_shadow"
    __table_args__ = (
        UniqueConstraint("bill_id", "source_key", name="uq_bill_versions_shadow_bill_key"),
        CheckConstraint("kind IN ('bill', 'act')", name="ck_bill_versions_shadow_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    bill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=False
    )
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    # 'bill': a file in /Bills/<session>/Public/<bill>/; 'act': /ACTS/<session>/Public/ACT<n>.pdf.
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version_label: Mapped[str] = mapped_column(String(64), nullable=False)
    # filed_date is the Central calendar day (what LegiScan and the chamber
    # use); filed_at is the exact UTC instant it came from.
    filed_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    filed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pdf_url: Mapped[str] = mapped_column(Text, nullable=False)
    doc_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    file_modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # False once the file is gone from its folder listing; the row stays.
    listed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")


class ArklegVersionFolder(Base):
    """One ArkLeg bill folder (/Bills/<session>/Public/<bill>/) as last listed."""

    __tablename__ = "arkleg_version_folders"
    __table_args__ = (
        PrimaryKeyConstraint("session_code", "bill_number", name="pk_arkleg_version_folders"),
    )

    session_code: Mapped[str] = mapped_column(String(16), nullable=False)
    bill_number: Mapped[str] = mapped_column(String(16), nullable=False)
    bill_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=True, index=True
    )
    folder_modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    listing_sha256: Mapped[str | None] = mapped_column(String(64))
    version_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # ok | anomaly | missing
    status: Mapped[str | None] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(Text)
    # Last successful listing / last listing attempt (failed or not).
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # agree | disagree | error, from the PreviousVersions page.
    crosscheck_status: Mapped[str | None] = mapped_column(String(16))
    crosscheck_note: Mapped[str | None] = mapped_column(Text)
    crosscheck_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Failed fetches in a row and when to try again; reset by an answer.
    crosscheck_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    crosscheck_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkerLease(Base):
    """Who may run a background job right now (workers/followup_lock.py)."""

    __tablename__ = "worker_leases"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BillVersionText(Base):
    """Extracted full text of a published bill version — the substrate for
    embedding bill text in-app and for version-to-version redline diffs.

    One row per `bill_versions` row (1:1). The raw PDF bytes are archived to
    object storage (`object_key` in the stateleg-documents bucket); the
    extracted text is denormalized here so the bill-text API and the diff
    engine never round-trip to the bucket. Populated by
    `workers/version_text_ingester` from `bill_versions.pdf_url` — the official
    ArkLeg `state_link`, a free direct fetch with no LegiScan budget cost.

    `pdf_sha256` lets the ingester skip re-extracting an unchanged source and
    detect silent re-posts (per the reconciliation policy — show the diff,
    don't overwrite). `extract_status` records failures explicitly
    (hide-not-fake): a row with status 'error'/'empty' is a tried-and-failed
    marker, not the absence that "no row" implies.
    """

    __tablename__ = "bill_version_texts"
    __table_args__ = (
        UniqueConstraint(
            "bill_version_id", name="uq_bill_version_texts_version"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    bill_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bill_versions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Object-storage key for the archived raw PDF; NULL if archival was
    # disabled or the upload failed (text extraction still succeeded).
    object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The pdf_url actually fetched (provenance — bill_versions.pdf_url can change).
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # SHA-256 of the fetched PDF bytes — change-detection + re-post detection.
    pdf_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Exact official archive resolution for a mutable vendor link. NULL on
    # legacy rows; those rows are not proof of the named historical version.
    source_resolution: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # Extracted plain text. Empty string when extract_status != 'ok'.
    text_content: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=""
    )
    char_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    # 'ok' | 'empty' (parsed but no extractable text — likely a scanned image)
    # | 'error' (download/parse failed).
    extract_status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="ok", index=True
    )
    extractor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    extracted_at: Mapped[datetime] = _created_at()
    # When the source document was actually pulled off arkleg over HTTP —
    # distinct from `extracted_at` (when we parsed text out of those bytes).
    # Stamped by the ingester at the moment of the fetch ATTEMPT, so an
    # extract_status='error' row (where extraction never happened) still says
    # when we last tried. The ingester's upsert refreshes it (unlike
    # `extracted_at`, which is insert-only), though today's `_select_pending`
    # only picks versions with no text row, so in practice it is set once.
    retrieved_at: Mapped[datetime] = _created_at()
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    version: Mapped[BillVersion] = relationship()


class StakeholderRegistration(Base):
    __tablename__ = "stakeholder_registrations"
    __table_args__ = (
        CheckConstraint("kind IN ('lobbyist', 'principal', 'association', 'agency', 'university')"),
        Index("ix_stakeholder_registrations_subjects", "subjects", postgresql_using="gin"),
        Index("ix_stakeholder_registrations_code_chapters", "code_chapters", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, server_default=func.gen_random_uuid())
    source_key: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, index=True)
    clients: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    subjects: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    code_chapters: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    registration_year: Mapped[int | None] = mapped_column(Integer)
    source_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class BillCodeCitation(Base):
    """An explicit Arkansas Code location in a single published bill version."""

    __tablename__ = "bill_code_citations"
    __table_args__ = (
        UniqueConstraint("bill_version_id", "citation", name="uq_bill_code_citations_version_citation"),
        Index("ix_bill_code_citations_location", "title", "chapter", "section"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    bill_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bills.id", ondelete="CASCADE"), index=True)
    bill_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bill_versions.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(Text)
    chapter: Mapped[str] = mapped_column(Text)
    section: Mapped[str] = mapped_column(Text)
    citation: Mapped[str] = mapped_column(Text, index=True)
    action_verb: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()


class BillVersionTextRevision(Base):
    """Append-only prior extraction, retained before a successful correction.

    The snapshot includes text, URL, hash, object key, resolution and fetch
    times. Raw objects use content-hash keys so replacement never erases them.
    """

    __tablename__ = "bill_version_text_revisions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    bill_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bill_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    previous: Mapped[dict] = mapped_column(JSONB, nullable=False)
    captured_at: Mapped[datetime] = _created_at()


class LegiscanBillSync(Base):
    """change_hash watermark for the LegiScan version ingester.

    One row per LegiScan bill_id seen in the AR masterlist. `change_hash` holds
    the masterlist hash as of our last SUCCESSFUL version ingest (NULL until the
    first) — comparing it against a fresh `getMasterListRaw` tells the ingester
    which bills actually changed, so it only spends a `getBill` query on those
    (LegiScan's free tier is capped at 30k queries/month).
    """

    __tablename__ = "legiscan_bill_sync"
    __table_args__ = (
        UniqueConstraint(
            "legiscan_bill_id", name="uq_legiscan_bill_sync_billid"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    legiscan_bill_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    legiscan_session_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # Our resolved bill, when the LegiScan measure maps to one we've ingested.
    bill_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bills.id", ondelete="SET NULL"), nullable=True, index=True
    )
    change_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = _created_at()


class LegiscanDatasetSync(Base):
    """Dataset-hash watermark for the LegiScan bulk-dataset ingester (MS).

    One row per OUR session synced from a LegiScan dataset (getDatasetList /
    getDataset). `dataset_hash` is LegiScan's per-dataset hash from the weekly
    getDatasetList — when it matches, the whole session costs zero getDataset
    pulls that cycle. Keyed on sessions.id (CASCADE): a re-created session
    simply re-pulls.
    """

    __tablename__ = "legiscan_dataset_sync"

    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    dataset_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    dataset_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_pulled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LegiscanApiUsage(Base):
    """Month-keyed LegiScan call counter (see workers/legiscan_usage.py).

    The key is a SHARED cross-repo budget (30k queries/month free tier) —
    this table is the alarm's source of truth across every process in this
    repo that uses it.
    """

    __tablename__ = "legiscan_api_usage"

    month: Mapped[str] = mapped_column(String(7), primary_key=True)  # 'YYYY-MM'
    calls: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    updated_at: Mapped[datetime] = _updated_at()


# ---------------------------------------------------------------------------
# Committees + meetings
# ---------------------------------------------------------------------------


class Committee(Base):
    __tablename__ = "committees"
    __table_args__ = (
        UniqueConstraint(
            "session_id", "arkleg_committee_id", name="uq_committees_session_extid"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    arkleg_committee_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    chamber: Mapped[str | None] = mapped_column(String(8), nullable=True)
    committee_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    session: Mapped[Session] = relationship(back_populates="committees")
    agendas: Mapped[list[CommitteeAgenda]] = relationship(
        back_populates="committee", cascade="all, delete-orphan"
    )
    scheduled_meetings: Mapped[list[ScheduledMeeting]] = relationship(
        back_populates="committee"
    )
    aliases: Mapped[list[CommitteeAlias]] = relationship(
        back_populates="committee", cascade="all, delete-orphan"
    )


class CommitteeMember(Base):
    """A legislator's seat on a committee, scraped from ArkLeg roster pages.

    Resolved to a platform legislator by exact full-name match; unresolved /
    ambiguous names are skipped by the scraper, never guessed.
    """

    __tablename__ = "committee_members"
    __table_args__ = (
        UniqueConstraint(
            "committee_id", "legislator_id", name="uq_committee_member"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    committee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("committees.id", ondelete="CASCADE"), nullable=False, index=True
    )
    legislator_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("legislators.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # chair | vice_chair | co_chair | member
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="member")
    chamber: Mapped[str | None] = mapped_column(String(16), nullable=True)
    synced_at: Mapped[datetime] = _created_at()


class CommitteeMemberHistory(Base):
    """Append-only audit of committee seat changes made by the roster scraper.

    One row per added, removed or changed seat, with the old and new role and
    chamber and the ArkLeg roster page it came from (reconciliation policy:
    show the diff, never overwrite silently).
    """

    __tablename__ = "committee_member_history"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # SET NULL so audit rows survive committee or legislator cleanup.
    committee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("committees.id", ondelete="SET NULL"), nullable=True
    )
    legislator_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("legislators.id", ondelete="SET NULL"), nullable=True
    )
    change: Mapped[str] = mapped_column(String(16), nullable=False)  # added | removed | changed
    old_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    new_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    old_chamber: Mapped[str | None] = mapped_column(String(16), nullable=True)
    new_chamber: Mapped[str | None] = mapped_column(String(16), nullable=True)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)


class ScheduledMeetingChange(Base):
    """Append-only audit of scheduled_meetings fields the FTP ingest changed.

    One row per changed field with old and new values (reconciliation policy:
    show the diff, never overwrite silently). SET NULL so audit rows survive
    meeting cleanup; arkleg_meeting_id keeps them attributable.
    """

    __tablename__ = "scheduled_meeting_changes"

    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("scheduled_meetings.id", ondelete="SET NULL"), nullable=True
    )
    arkleg_meeting_id: Mapped[str] = mapped_column(String(32), nullable=False)
    field: Mapped[str] = mapped_column(String(32), nullable=False)
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CommitteeAgenda(Base):
    __tablename__ = "committee_agendas"
    __table_args__ = (
        UniqueConstraint(
            "committee_id",
            "meeting_date",
            "item_order",
            name="uq_committee_agendas_natural",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    committee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("committees.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    meeting_date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    bill_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bills.id", ondelete="SET NULL"), nullable=True, index=True
    )
    bill_subtitle: Mapped[str | None] = mapped_column(Text, nullable=True)
    item_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 'ftp' = authoritative CommitteeAgendas.txt row (DELETE+INSERT each
    # poll). 'html_pdf' = gap-fill from scraped agenda PDF. FTP wins when
    # both exist for the same (committee, meeting_date); the HTML path
    # only inserts measures that FTP didn't already attach.
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ftp", server_default="ftp", index=True
    )
    # The agenda PDF lists this bill under its DEFERRED BILLS heading: parked,
    # not taken up at this meeting. Deferred rows never count as "on the
    # agenda" for alerts (hearing_scheduled, agenda_changed, agenda_posted).
    is_deferred: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # The bill was on this meeting's deferred list and has moved back onto
    # the live agenda. Sticky until the bill is deferred again.
    pulled_from_deferred: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = _created_at()

    committee: Mapped[Committee] = relationship(back_populates="agendas")


class ScheduledMeeting(Base):
    __tablename__ = "scheduled_meetings"
    __table_args__ = (
        UniqueConstraint(
            "jurisdiction",
            "arkleg_meeting_id",
            name="uq_scheduled_meetings_jurisdiction_meeting",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    jurisdiction: Mapped[str] = _jurisdiction()
    arkleg_meeting_id: Mapped[str] = mapped_column(String(32), nullable=False)
    committee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("committees.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    meeting_date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    location: Mapped[str | None] = mapped_column(String(256), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ArkLeg's "Legislative Meeting" boolean (col 4 of ScheduledMeetings.txt).
    # Distinguishes committee hearings/floor sessions (true) from press
    # conferences, lobby gatherings, etc. (false).
    is_legislative: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Derived from "Special Meeting Time" (col 9) — ArkLeg encodes
    # cancellations there ("Meeting Cancelled" string), not in a dedicated
    # column. We surface it as a structured boolean so the UI can mark
    # cancelled meetings without keyword-matching on the client.
    is_cancelled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Deterministic join key shared with media. `YYYY-MM-DD-<slug>`
    # derived from `meeting_date` (AR-local) + alias-resolved committee
    # canonical name. INSERT-only — see ingester upsert. Nullable for
    # rows where committee_id can't be resolved.
    # Indexed by migration 0015 (partial index WHERE NOT NULL).
    arkleg_hearing_slug: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Agenda PDF discovered via HTML calendar scrape (NOT in FTP feed).
    # `agenda_pdf_fetched_at` gates the daily re-poll — we re-download
    # until meeting_date passes, then leave the row alone.
    agenda_pdf_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    agenda_pdf_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # sha256 of the last-fetched agenda PDF bytes. Lets the ingester detect an
    # in-place edit under the SAME url (Stage-1's url-string diff never fires
    # for those) and skip redundant re-extraction when the bytes are unchanged.
    agenda_pdf_content_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    # Object-storage key of the archived agenda PDF bytes (latest version;
    # keys are content-addressed, so prior revisions stay in the bucket).
    # NULL when archival is disabled or the upload failed.
    agenda_pdf_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Full text extracted from the agenda PDF (pypdf), NUL-stripped. Stored so
    # agendas with no bill numbers (interim/ALC study meetings, rules review)
    # are still surfaced and searchable — and so watchlists can match agenda
    # content (topics/agencies/legislators), not just the bills regex-pulled
    # into committee_agendas. Populated on the extraction path in
    # _ingest_html_agendas; existing rows are backfilled.
    agenda_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    committee: Mapped[Committee | None] = relationship(
        back_populates="scheduled_meetings"
    )


class AgendaSnapshot(Base):
    """Historical agenda captures for diff comparison. Written by the
    arkleg_html_calendar scraper on each scrape; consumed by
    emit_agenda_changed_events."""

    __tablename__ = "agenda_snapshots"

    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    bill_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'html_calendar'")
    )


class MeetingDocument(Base):
    """A file posted for a committee meeting on the ArkLeg calendar's
    attachments modal — exhibits, agency letters, reports, draft minutes.
    Distinct from the agenda PDF (scheduled_meetings.agenda_pdf_url).

    Rows are inserted link-first at calendar discovery (`extract_status`
    'pending'), then a separate ingester pass downloads the PDF, archives
    the bytes to object storage (`object_key`), and extracts text —
    mirroring `BillVersionText`. Non-PDF attachments stay 'skipped'.
    `pdf_sha256` short-circuits unchanged re-downloads. `extract_status`
    records failures explicitly (hide-not-fake).
    """

    __tablename__ = "meeting_documents"
    __table_args__ = (
        UniqueConstraint(
            "meeting_id", "url", name="uq_meeting_documents_meeting_url"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Display label from the modal anchor text (falls back to the decoded
    # filename); `url` is the absolute arkleg FTPDocument link.
    label: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    file_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    item_order: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    # Gates re-download (daily while the meeting is near); NULL = never fetched.
    fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pdf_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    text_content: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=""
    )
    char_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    # 'pending' (discovered, not yet fetched) | 'ok' | 'empty' | 'error'
    # | 'skipped' (non-PDF; never fetched).
    extract_status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="pending", index=True
    )
    extractor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    extracted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    meeting: Mapped[ScheduledMeeting] = relationship()


class MeetingDocumentSnapshot(Base):
    """Historical captures of a meeting's document list for diff comparison
    (the agenda_snapshots pattern). Written by the ingester's document upsert
    on each poll (idempotent — skipped when unchanged); consumed by
    emit_document_change_events to detect added/removed documents."""

    __tablename__ = "meeting_document_snapshots"

    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    # Array of {label, url, file_type} objects; diffed by url.
    documents: Mapped[list] = mapped_column(JSONB, nullable=False)


class CommitteeAlias(Base):
    __tablename__ = "committee_aliases"
    __table_args__ = (
        CheckConstraint(
            "source IN ('ftps_canonical', 'calendar_scrape', 'manual')",
            name="ck_committee_aliases_source",
        ),
        UniqueConstraint(
            "session_id", "normalized", name="uq_committee_aliases_session_normalized"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    committee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("committees.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # `alias` preserves the original casing as observed; `normalized` is
    # the lookup key (uppercase, whitespace-collapsed) and is what the
    # UNIQUE constraint enforces.
    alias: Mapped[str] = mapped_column(Text, nullable=False)
    normalized: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    first_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    committee: Mapped[Committee] = relationship(back_populates="aliases")
    history: Mapped[list[CommitteeAliasHistory]] = relationship(
        back_populates="alias", cascade="all, delete-orphan"
    )


class CommitteeAliasHistory(Base):
    __tablename__ = "committee_alias_history"

    id: Mapped[uuid.UUID] = _uuid_pk()
    alias_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("committee_aliases.id", ondelete="CASCADE"),
        nullable=False,
    )
    # SET NULL so the audit row survives committee garbage collection
    # at session rollover.
    old_committee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("committees.id", ondelete="SET NULL"), nullable=True
    )
    new_committee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("committees.id", ondelete="SET NULL"), nullable=True
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    alias: Mapped[CommitteeAlias] = relationship(back_populates="history")


# ---------------------------------------------------------------------------
# Entity resolution
# ---------------------------------------------------------------------------


class Entity(Base):
    __tablename__ = "entities"

    id: Mapped[uuid.UUID] = _uuid_pk()
    canonical_name: Mapped[str] = mapped_column(String(256), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    aliases: Mapped[list[EntityAlias]] = relationship(
        back_populates="entity", cascade="all, delete-orphan"
    )


class EntityAlias(Base):
    __tablename__ = "entity_aliases"
    __table_args__ = (
        UniqueConstraint("alias", "source", name="uq_entity_aliases_alias_source"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    entity_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("entities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    alias: Mapped[str] = mapped_column(String(256), nullable=False)
    normalized: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = _created_at()

    entity: Mapped[Entity] = relationship(back_populates="aliases")


# ---------------------------------------------------------------------------
# People DB (Public scope only)
#
# Public-record identities: legislators, agency officials, lobbyists, staff,
# local officials, advocates and public witnesses, plus their dated
# affiliations, hearing appearances and source receipts. Nothing here may
# carry Organization, Client or Personal memory; those scopes link to these
# rows by ID from their own tables. Enums are String + named CHECK, never a
# native PG enum (see migration 20261221_people_db).
# ---------------------------------------------------------------------------


class Person(Base):
    __tablename__ = "people"
    __table_args__ = (
        CheckConstraint(
            "primary_kind IN ('legislator','agency_official','lobbyist',"
            "'legislative_staff','local_official','advocate','public_witness')",
            name="ck_people_primary_kind",
        ),
        CheckConstraint(
            "verification_status IN ('verified','self_identified','inferred')",
            name="ck_people_verification_status",
        ),
        CheckConstraint(
            "merged_into_person_id IS NULL OR merged_into_person_id <> id",
            name="ck_people_no_self_merge",
        ),
        Index(
            "uq_people_legislator_id",
            "legislator_id",
            unique=True,
            postgresql_where=text("legislator_id IS NOT NULL"),
        ),
        Index("ix_people_jurisdiction_normalized", "jurisdiction", "normalized_name"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    entity_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("entities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    canonical_name: Mapped[str] = mapped_column(String(256), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(256), nullable=False)
    primary_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    jurisdiction: Mapped[str] = _jurisdiction()
    legislator_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("legislators.id", ondelete="SET NULL"), nullable=True
    )
    # Strictly public-record. Never organization or personal notes.
    bio_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # [{url, label, retrieved_at}]
    public_urls: Mapped[list[dict]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    verification_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="inferred", server_default="inferred"
    )
    # Reversible merge: the losing row points at the survivor and keeps its own
    # aliases/evidence, so clearing this column fully undoes the merge.
    merged_into_person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("people.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    aliases: Mapped[list[PersonAlias]] = relationship(
        back_populates="person", cascade="all, delete-orphan"
    )


class PersonAlias(Base):
    __tablename__ = "person_aliases"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "normalized_alias", "alias_type", name="uq_person_aliases_natural"
        ),
        CheckConstraint(
            "alias_type IN ('formal','nickname','title_ref','former_name','phonetic_asr')",
            name="ck_person_aliases_alias_type",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    person_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True
    )
    alias_text: Mapped[str] = mapped_column(String(256), nullable=False)
    normalized_alias: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    # Space-joined per-token phonetic code (people_identity.phonetic_key) so an
    # ASR mishearing finds its person with one indexed lookup.
    phonetic_key: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    alias_type: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = _created_at()

    person: Mapped[Person] = relationship(back_populates="aliases")


class Organization(Base):
    __tablename__ = "organizations"
    __table_args__ = (
        UniqueConstraint(
            "jurisdiction", "normalized_name", name="uq_organizations_jurisdiction_name"
        ),
        CheckConstraint(
            "org_type IN ('state_agency','lobbying_firm','association','corporation',"
            "'university','municipality','legislature','board_commission','other')",
            name="ck_organizations_org_type",
        ),
        CheckConstraint(
            "parent_org_id IS NULL OR parent_org_id <> id", name="ck_organizations_no_self_parent"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    entity_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("entities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(256), nullable=False)
    org_type: Mapped[str] = mapped_column(String(32), nullable=False, default="other")
    jurisdiction: Mapped[str] = _jurisdiction()
    parent_org_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Short names and acronyms: ["DHS", "Arkansas DHS"].
    aliases: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    official_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class PersonAffiliation(Base):
    """A dated, sourced person->organization relationship.

    `registered_lobbyist_for` (a client on a lobbyist registration) is kept
    separate from `employee` (the lobbyist's own firm): a contract lobbyist
    works FOR the firm and lobbies ON BEHALF OF each client.
    """

    __tablename__ = "person_affiliations"
    __table_args__ = (
        CheckConstraint(
            "rel_type IN ('employee','registered_lobbyist_for','committee_chair',"
            "'committee_member','board_member','staff','consultant')",
            name="ck_person_affiliations_rel_type",
        ),
        CheckConstraint(
            "valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from",
            name="ck_person_affiliations_dates",
        ),
        Index(
            "uq_person_affiliations_natural",
            "person_id",
            "organization_id",
            "rel_type",
            text("coalesce(role_title, '')"),
            text("coalesce(valid_from, '0001-01-01'::date)"),
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    person_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role_title: Mapped[str | None] = mapped_column(String(256), nullable=True)
    rel_type: Mapped[str] = mapped_column(String(32), nullable=False)
    jurisdiction: Mapped[str] = _jurisdiction()
    valid_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    valid_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()


class TestimonyAppearance(Base):
    """One person (or hearing-local unresolved name) speaking at one hearing.

    `stated_capacity` is what the witness said ("on behalf of WorkEd
    Consulting"); it is NOT an employment claim and never writes an
    affiliation by itself.
    """

    __test__ = False  # not a pytest test class despite the name
    __tablename__ = "testimony_appearances"
    __table_args__ = (
        CheckConstraint(
            "person_id IS NOT NULL OR unresolved_name IS NOT NULL",
            name="ck_testimony_appearances_who",
        ),
        CheckConstraint(
            "position IN ('for','against','neutral','informational','unknown')",
            name="ck_testimony_appearances_position",
        ),
        CheckConstraint(
            "attribution_status IN ('confirmed','self_identified','inferred')",
            name="ck_testimony_appearances_attribution",
        ),
        Index(
            "uq_testimony_appearances_seg",
            "hearing_id",
            "first_seg_idx",
            unique=True,
            postgresql_where=text("first_seg_idx IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # RESTRICT: people are merged, never deleted out from under an appearance
    # (SET NULL would also violate ck_testimony_appearances_who).
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("people.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    unresolved_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # App-level reference into the media DB. No cross-DB FK.
    hearing_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    scheduled_meeting_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("scheduled_meetings.id", ondelete="SET NULL"), nullable=True, index=True
    )
    bill_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bills.id", ondelete="SET NULL"), nullable=True, index=True
    )
    representing_org_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    stated_capacity: Mapped[str | None] = mapped_column(Text, nullable=True)
    position: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown", server_default="unknown"
    )
    first_seg_idx: Mapped[int | None] = mapped_column(Integer, nullable=True)
    start_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    end_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    attribution_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="inferred", server_default="inferred"
    )
    receipts: Mapped[list[dict]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    created_at: Mapped[datetime] = _created_at()


class PersonEvidence(Base):
    """A dated source receipt behind one claim about a person.

    Corrections never overwrite: the new row is inserted and the old row is
    marked `superseded` with `superseded_by_id` pointing at it.
    """

    __tablename__ = "person_evidence"
    __table_args__ = (
        CheckConstraint(
            "claim_kind IN ('identity','affiliation','spelling','role','appearance')",
            name="ck_person_evidence_claim_kind",
        ),
        CheckConstraint(
            "verification_state IN ('verified','inferred','superseded')",
            name="ck_person_evidence_state",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    person_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True
    )
    claim_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    claim_value: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    retrieved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="inferred", server_default="inferred"
    )
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("person_evidence.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = _created_at()


# ---------------------------------------------------------------------------
# Tenants / users / module registry
# ---------------------------------------------------------------------------


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = _uuid_pk()
    clerk_org_id: Mapped[str | None] = mapped_column(
        String(64), unique=True, nullable=True
    )
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    users: Mapped[list[User]] = relationship(back_populates="tenant")
    org_modules: Mapped[list[OrgModule]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan"
    )


# Default `users.email_event_cadences` for a newly created account: matches the
# Daily Brief preset in `alert_policy.py` (hearings immediate; agendas, bill
# movement, amendments and watch-list topics daily; document churn and fiscal
# impacts off). Hardcoded rather than derived from
# `notifier.SUBSCRIBABLE_EVENT_TYPES` to avoid an import cycle; a test asserts
# the two key sets agree.
USER_DEFAULT_EVENT_CADENCES: dict[str, str] = {
    "agenda_amendment": "daily",
    "agenda_changed": "daily",
    "agenda_published": "daily",
    "agenda_revised": "daily",
    "amendment_filed": "daily",
    "document_added": "off",
    "document_removed": "off",
    "document_revised": "off",
    "fiscal_impact_posted": "off",
    "hearing_scheduled": "immediate",
    "important_action": "daily",
    "new_bill_filed": "off",
    "recommended_for_study": "daily",
    "status_changed": "daily",
    "topic_match": "daily",
    "vote_recorded": "daily",
    "watchlist_bill_added": "daily",
}

_USER_DEFAULT_CADENCES_SQL = (
    "'{"
    + ", ".join(f'"{t}": "{c}"' for t, c in USER_DEFAULT_EVENT_CADENCES.items())
    + "}'::jsonb"
)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "email_cadence IN ('immediate', 'daily', 'weekly')",
            name="ck_users_email_cadence",
        ),
        CheckConstraint(
            "email_event_types IS NULL "
            "OR jsonb_typeof(email_event_types) = 'array'",
            name="ck_users_email_event_types_array",
        ),
        CheckConstraint(
            "jsonb_typeof(email_event_cadences) = 'object'",
            name="ck_users_event_cadences_object",
        ),
        # Every VALUE must be one of the four cadences. An unrecognised one is
        # read by the notifier's SQL CASE branches as zero hours, i.e. "always
        # due", which silently converts a weekly subscriber to per-poll mail.
        CheckConstraint(
            "NOT jsonb_path_exists(email_event_cadences, "
            "'$.* ? (@.type() != \"string\" || (@ != \"off\" && "
            '@ != "immediate" && @ != "daily" && @ != "weekly"))\')',
            name="ck_users_event_cadences_values",
        ),
        CheckConstraint(
            "jsonb_typeof(email_digest_clocks) = 'object'",
            name="ck_users_digest_clocks_object",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    clerk_user_id: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False
    )
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True, index=True
    )
    email: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # Account-level email opt-in. Default ON with the Daily Brief cadence map
    # above so newly onboarded users receive daily digests and immediate hearing
    # alerts out of the box without getting spammed by document churn.
    email_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # When the person last read their alert inbox (GET /me/alerts marks
    # older rows read). Null means never. Migration 20261111_cc_sync_watch_groups.
    alerts_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # ── DEAD STORAGE as of migration 0044. Do not read, do not write. ──────
    # These three were the scalar cadence model. `email_event_cadences` and
    # `email_digest_clocks` below replaced them wholesale in one commit — no
    # code path reads one while writing the other. They are kept only so
    # 0044's downgrade is a true revert, and a later cleanup migration drops
    # them. Their values are frozen at whatever they held on 2026-08-05.
    email_cadence: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'immediate'")
    )
    email_last_digest_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    email_event_types: Mapped[list | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # ── The live cadence model ─────────────────────────────────────────────
    # `{event_type: off | immediate | daily | weekly}`, the same shape as
    # `email_subscribers.event_cadences`. Tal's decision D17d: cadence is
    # chosen per alert type, so one person can have a hearing move land in
    # their inbox at once while everything else waits for the daily roundup.
    #
    # A missing key reads as `off`, and `off` IS the opt-out — one field
    # answers both "do you want this type" and "how loudly", so there is no
    # second allowlist that can disagree with it.
    #
    # It gates the two user passes (per-user tracked-bill alerts and the user
    # topic_match digest) and nothing else. `immediate` rides the per-event
    # passes; `daily`/`weekly` are withheld from them and drained into one
    # digest by the cadence pass once that bucket's window elapses (see
    # workers/notifier.py dispatch_cadence_digests).
    # It does NOT gate tenant fan-out timing: a member of an `immediate`
    # tenant still receives that tenant's mail immediately whatever they set
    # here, because tenant timing is `tenant_watch_settings.notify_cadence`.
    # A type set to `off` here DOES drop them from that tenant's fan-out for
    # that type, which is exactly what the old allowlist did.
    email_event_cadences: Mapped[dict] = mapped_column(
        JSONB(), nullable=False, server_default=text(_USER_DEFAULT_CADENCES_SQL)
    )
    # Cadence bookkeeping: `{cadence: iso8601}` — when each of this user's
    # buckets was last drained. A missing key = never sent = due now. It
    # answers *when*, never *whether* a row was delivered;
    # alert_events.dispatched_at is the only delivery record. Advanced only on
    # a fully successful send, so a failure retries at once.
    #
    # A map rather than one timestamp because cadence is per type: someone can
    # be mid-window on `daily` and mid-window on `weekly` simultaneously, and a
    # single clock would let a daily drain reset the weekly window and suppress
    # the weekly roundup indefinitely.
    email_digest_clocks: Mapped[dict] = mapped_column(
        JSONB(), nullable=False, server_default=text("'{}'::jsonb")
    )
    # "I am Rep./Sen. ___": the legislator this account belongs to, chosen by
    # the reader in preferences. Drives "Your committee" in the reader's
    # calendar. SET NULL so a legislator cleanup never deletes an account.
    legislator_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("legislators.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    tenant: Mapped[Tenant | None] = relationship(back_populates="users")


class LegislatorLink(Base):
    """Admin-verified binding between a Clerk user and a legislator row.

    Strictly separate from self-declared `users.legislator_id` (/me/preferences):
    only rows here are returned as verified by `GET /api/service/legislator-link/{id}`.
    """

    __tablename__ = "legislator_links"

    clerk_user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    legislator_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("legislators.id", ondelete="CASCADE"), nullable=False, index=True
    )
    verified_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    verified_by: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class EmailSuppression(Base):
    """One row per address that has asked us to stop emailing it.

    Keyed on the ADDRESS, not on `users.id`. Literal
    `tenant_watch_settings.notify_emails` recipients are raw strings with no
    user row of their own, so an address is the only identifier every recipient
    shares, and it is what lets story 3.5's email-only subscribers reuse this
    table unchanged.

    Read at SEND time by every notifier pass, the same discipline as
    `users.email_enabled`. Suppressing an address that maps to a user also
    sets that user's `email_enabled = false`, so the two never disagree.
    """

    __tablename__ = "email_suppressions"

    # Lowercased + trimmed by the writer. Send-time lookups compare
    # lower(...) on both sides, so a row written any other way still matches.
    email: Mapped[str] = mapped_column(String(256), primary_key=True)
    suppressed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # 'one_click' | 'link' | 'preferences'. Support context only, never a gate.
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'link'")
    )


class EmailSubscriber(Base):
    """An email address that receives alerts with NO app account (FR73).

    The third recipient population, alongside `users` rows and literal
    `tenant_watch_settings.notify_emails` strings.

    Why not a `users` row
    ---------------------
    `users.clerk_user_id` is NOT NULL and UNIQUE, and every auth path treats it
    as a real Clerk account. A synthetic id for someone who has no Clerk
    account is a permanent lie in that column, and it has to be reconciled by
    hand the day that person does sign up. So this is its own concept, and
    `users` keeps meaning what it means today.

    Where the targeting lives
    -------------------------
    In `tenant_watch_subscriptions`, under this row's reserved `tenant_key`
    (`sub:<id>`). That table is the alert engine's targeting spine and
    `tenant_key` is opaque TEXT, so every emitter in `workers/alert_events.py`
    already fans out to a subscriber with no change. The two existing recipient
    paths cannot see these rows: both INNER JOIN `tenant_watch_settings`, and a
    subscriber never has a row there.

    Cadence
    -------
    `event_cadences` is a MAP from the start, not a scalar plus an allowlist.
    Cadence is chosen per alert type (D17), and `off` inside the map IS the
    opt-out, so there is no second field that can contradict the first. See the
    0043 migration for the full reasoning.

    Unsubscribe
    -----------
    Not a column here. `email_suppressions` is address-keyed and enforced at
    send time by every pass, including this one, so a subscriber who
    unsubscribes is stopped by the same gate that stops everyone else.
    """

    __tablename__ = "email_subscribers"
    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(event_cadences) = 'object'",
            name="ck_email_subscribers_cadences_object",
        ),
        CheckConstraint(
            "NOT jsonb_path_exists(event_cadences, "
            "'$.* ? (@.type() != \"string\" || (@ != \"off\" && "
            '@ != "immediate" && @ != "daily" && @ != "weekly"))\')',
            name="ck_email_subscribers_cadence_values",
        ),
        CheckConstraint(
            "jsonb_typeof(last_digest_at) = 'object'",
            name="ck_email_subscribers_last_digest_object",
        ),
        CheckConstraint(
            "tenant_key LIKE 'sub:%'",
            name="ck_email_subscribers_tenant_key_prefix",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # Lowercased + trimmed by the writer, like email_suppressions.email, so the
    # token subject, the suppression key and every send-time comparison agree.
    email: Mapped[str] = mapped_column(String(256), nullable=False)
    # The reserved tenant_watch_subscriptions.tenant_key this subscriber owns.
    # Stored, not derived, so the notifier joins on an indexed equality.
    tenant_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # NULL until the address confirms. Anyone can type anyone's address into a
    # public form, so an unconfirmed subscriber is never mailed. Enforced at
    # SEND time, like every other opt-in gate here.
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    confirmation_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # {event_type: 'off' | 'immediate' | 'daily' | 'weekly'}. A missing key
    # reads as 'off', so a row with no preferences receives nothing.
    event_cadences: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    # {cadence: iso8601} — per-BUCKET digest clocks. One scalar cannot serve a
    # subscriber who is mid-window on `daily` and on `weekly` at once, which
    # per-type cadence makes routine. Bookkeeping only; see
    # User.email_last_digest_at.
    last_digest_at: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class OrgModule(Base):
    __tablename__ = "org_modules"
    __table_args__ = (
        UniqueConstraint("tenant_id", "module_name", name="uq_org_modules_natural"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    module_name: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    tenant: Mapped[Tenant] = relationship(back_populates="org_modules")


# The organization's own priority on a bill (org_bill_records.priority, written
# raw by api/org_workspace.py). NULL is unset, which sorts after 'watch'.
BillPriority = Literal["top", "high", "watch"]
BILL_PRIORITIES: tuple[str, ...] = ("top", "high", "watch")


class OrgDigestPref(Base):
    """One reader's evening digest setting in one workspace.

    tenant_key is the workspace owner: `org:<clerk org id>`, or
    `user:<clerk user id>` for a personal account (clerk_user_id is then the
    same person). A reader with no row, or with enabled false, gets no digest.
    hour is the Central hour (15 to 22) at or after which that day's digest
    may go out. Once-per-Central-day is enforced by the org_mail_sends
    dedupe_key (owner, reader, Central date), not here.
    """

    __tablename__ = "org_digest_prefs"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_key", "clerk_user_id", name="pk_org_digest_prefs"),
        CheckConstraint("hour BETWEEN 15 AND 22", name="ck_org_digest_prefs_hour"),
        CheckConstraint(
            "tenant_key LIKE 'org:%' OR tenant_key LIKE 'user:%'",
            name="ck_org_digest_prefs_tenant_key",
        ),
        Index(
            "ix_org_digest_prefs_enabled",
            "tenant_key",
            postgresql_where=text("enabled"),
        ),
        Index("ix_org_digest_prefs_user", "clerk_user_id"),
    )

    tenant_key: Mapped[str] = mapped_column(Text, nullable=False)
    clerk_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    hour: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("18")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


# ---------------------------------------------------------------------------
# Cross-device tracking + alerts (Phase 1.5)
# ---------------------------------------------------------------------------


class UserCalendarLink(Base):
    """A reader's two calendar links, one row per account.

    feed_token_hash: SHA-256 (hex) of the token in their private subscribe
    feed URL (/api/calendar/<token>.ics). Only the hash is stored, so the URL
    is shown once; rotating replaces the hash and the old URL stops working.

    external_url: the private ICS address of their own Outlook or Google
    calendar, which we overlay in the app. It is a secret capability URL:
    never logged, never returned in full.
    """

    __tablename__ = "user_calendar_links"
    __table_args__ = (
        UniqueConstraint(
            "feed_token_hash", name="uq_user_calendar_links_feed_token_hash"
        ),
        CheckConstraint(
            "feed_scope IN ('tracked', 'all')",
            name="ck_user_calendar_links_feed_scope",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    feed_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    feed_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    feed_org_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    feed_scope: Mapped[str] = mapped_column(
        String(16), nullable=False, default="tracked", server_default="tracked"
    )
    external_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_saved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class UserCalendarOAuth(Base):
    """One OAuth calendar connection for a reader (Microsoft Outlook or Google
    Calendar). A reader may connect multiple calendars simultaneously (e.g.
    work Outlook + personal Google).

    refresh_token_enc and access_token_enc are Fernet ciphertext under
    CALENDAR_TOKEN_KEY. Tokens are never logged and never returned.
    """

    __tablename__ = "user_calendar_oauth"
    __table_args__ = (
        CheckConstraint(
            "provider IN ('outlook', 'google')", name="ck_user_calendar_oauth_provider"
        ),
        CheckConstraint(
            "push_scope IN ('tracked', 'all')", name="ck_user_calendar_oauth_push_scope"
        ),
        Index("ix_user_calendar_oauth_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    account_email: Mapped[str | None] = mapped_column(Text, nullable=True)
    refresh_token_enc: Mapped[str] = mapped_column(Text, nullable=False)
    access_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    access_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    can_read: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    can_write: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    push_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    push_calendar_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    push_org_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    push_scope: Mapped[str] = mapped_column(
        String(16), nullable=False, default="tracked", server_default="tracked"
    )
    last_pushed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_push_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_push_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class CalendarOAuthTicket(Base):
    """A finished provider sign-in parked until the app completes it. The
    callback writes it; POST /me/calendar/oauth/complete takes it (once, within
    TICKET_TTL_S) and saves the connection only for the reader who started the
    flow. Only digests of the ticket and the flow ID are stored, and the tokens
    are Fernet ciphertext under CALENDAR_TOKEN_KEY.
    """

    __tablename__ = "calendar_oauth_tickets"

    ticket_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    flow_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    tokens_enc: Mapped[str] = mapped_column(Text, nullable=False)
    want_push: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    push_scope: Mapped[str] = mapped_column(
        String(16), nullable=False, default="tracked", server_default="tracked"
    )
    org_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = _created_at()


class UserCalendarPushEvent(Base):
    """One StateGov meeting synced into a reader's dedicated secondary
    "StateGov" calendar on Google or Outlook. `content_hash` is the SHA-256 of
    the last pushed event payload so unchanged meetings never trigger writes."""

    __tablename__ = "user_calendar_push_events"
    __table_args__ = (
        PrimaryKeyConstraint(
            "connection_id", "meeting_id", name="pk_user_calendar_push_events"
        ),
        CheckConstraint(
            "provider IN ('outlook', 'google')",
            name="ck_user_calendar_push_events_provider",
        ),
        Index("ix_user_calendar_push_events_user_cal", "user_id", "calendar_id"),
        Index("ix_user_calendar_push_events_conn_cal", "connection_id", "calendar_id"),
    )

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_calendar_oauth.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    calendar_id: Mapped[str] = mapped_column(Text, nullable=False)
    external_event_id: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class TrackedBill(Base):
    __tablename__ = "tracked_bills"
    __table_args__ = (
        PrimaryKeyConstraint("user_id", "bill_id"),
        CheckConstraint(
            "tag IN ('for', 'against', 'monitor')",
            name="ck_tracked_bills_tag",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    bill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tag: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'monitor'")
    )
    created_at: Mapped[datetime] = _created_at()


class TrackedCommittee(Base):
    __tablename__ = "tracked_committees"
    __table_args__ = (PrimaryKeyConstraint("user_id", "committee_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    committee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("committees.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = _created_at()


class BillAlertSubscription(Base):
    __tablename__ = "bill_alert_subscriptions"
    __table_args__ = (
        PrimaryKeyConstraint("user_id", "bill_id", "channel"),
        CheckConstraint(
            "channel IN ('email', 'sms', 'push')",
            name="ck_bill_alert_subscriptions_channel",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    bill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = _created_at()


class TenantWatchSubscription(Base):
    """Derived, tenant-keyed watch subscription (stage-2 watchlists contract).

    The StateGov app owns watchlist contents; this table is the substrate's
    read-model of them so detectors can fire tenant-scoped alerts. One row per
    app watchlist_item, keyed by the app's item uuid — the same id stamped on
    emitted events as `subscription_item_id`. Declaratively replaced by
    PUT /api/tenants/{tenant_key}/watch-subscriptions; never edited here.
    `tenant_key` is the APP's tenant id (opaque — not this repo's tenants FK).
    """

    __tablename__ = "tenant_watch_subscriptions"
    __table_args__ = (
        CheckConstraint(
            "item_type IN ('bill', 'committee', 'topic', 'hearing', 'legislator')",
            name="ck_tws_item_type",
        ),
        CheckConstraint(
            "(item_type = 'bill' AND bill_id IS NOT NULL)"
            " OR (item_type = 'committee' AND committee_id IS NOT NULL)"
            " OR (item_type = 'topic' AND topic_terms IS NOT NULL)"
            " OR (item_type = 'hearing' AND scheduled_meeting_id IS NOT NULL)"
            " OR (item_type = 'legislator' AND legislator_ref IS NOT NULL)",
            name="ck_tws_ref_matches_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_key: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    watchlist_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    item_type: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    jurisdiction: Mapped[str] = mapped_column(String(8), nullable=False)
    bill_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=True, index=True
    )
    committee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("committees.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # item_type='hearing': follow ONE meeting — agenda + document changes
    # for just that hearing, without the committee-wide fan-out.
    scheduled_meeting_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    topic_terms: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # The negative half of a topic subscription (migration 0045). A bill whose
    # title or subtitle contains ANY excluded term emits nothing, even when a
    # positive term also matched, so an exclusion beats the broad term that
    # dragged the bill in. NULL means no exclusions, which is every row that
    # predates the column and every app tenant.
    #
    # Declared here even though `emit_topic_match_events` reads it through raw
    # SQL: `topic_terms` right above is declared, and a column that exists in
    # the schema but not on the model is exactly the drift that makes a later
    # ORM read silently return nothing.
    exclude_terms: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Migration 0055 (core follows, D22 as amended 2026-10-26). `label` is the
    # follow's display label as the app saved it; `watchlist_label` names the
    # group it sits in (a Floor client, a legacy watchlist). `legislator_ref`
    # is a followed member by the app's slug: stored so the core holds the
    # whole list, read by no detector yet.
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    watchlist_label: Mapped[str | None] = mapped_column(Text, nullable=True)
    legislator_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class TenantWatchSettings(Base):
    """Per-tenant notification settings synced alongside subscriptions.

    notify_emails = tenant members opted into email, computed by the app (the
    substrate stays org-ignorant). Email fan-out to these is a later pass —
    stored now so the PUT contract is stable.
    """

    __tablename__ = "tenant_watch_settings"
    __table_args__ = (
        CheckConstraint(
            "notify_cadence IN ('immediate', 'daily', 'weekly')",
            name="ck_tws_notify_cadence",
        ),
        CheckConstraint(
            "notify_event_types IS NULL "
            "OR jsonb_typeof(notify_event_types) = 'array'",
            name="ck_tws_notify_event_types_array",
        ),
    )

    tenant_key: Mapped[str] = mapped_column(Text, primary_key=True)
    notify_emails: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    # Member CLERK IDS — the notifier resolves email + email_enabled at send
    # time so opt-in stays enforced where it lives (users.email_enabled).
    notify_clerk_user_ids: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    # DELIBERATELY STILL A SCALAR, unlike users.email_event_cadences and
    # email_subscribers.event_cadences. Three reasons, in order of weight:
    #
    #  1. This is not a person, it is an ORGANIZATION'S routing config. Its
    #     cadence answers "how often does this org's shared notify list get
    #     mail", which is one question with one answer. Per-type cadence (D17d)
    #     is a preference an individual recipient expresses in the alert
    #     picker, and no picker writes this table.
    #  2. This table is replaced wholesale by the StateGov app's
    #     `PUT /api/tenants/{key}/watch-subscriptions`. Changing its shape is a
    #     change to a cross-repo contract, and the app would have to ship the
    #     new payload before the substrate could read it. That coordination
    #     buys nothing here.
    #  3. D13 retires the app's Watch surfaces once the alert picker ships, so
    #     this path is on its way out, not its way in.
    #
    # The retirement horizon in notifier._retention_hours still unions this
    # column with the two map-shaped sources, so a weekly TENANT's withheld
    # backlog is protected exactly as it was.
    notify_cadence: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'immediate'")
    )
    # Cadence bookkeeping: when this tenant last received a digest. One
    # timestamp, not a map, because the cadence above is one scalar — see
    # User.email_digest_clocks for why the per-type populations need a map.
    notify_last_digest_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # none_as_null for the same reason as users.email_event_types above.
    notify_event_types: Mapped[list | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # Set on a legacy app tenant once scripts/carry_over_legacy_follows.py has
    # copied its follows to the Clerk-keyed owner named here (migration 0055).
    # The notifier skips a superseded tenant so a carried follow never mails
    # twice, and the legacy watch PUT refuses it. The legacy rows stay.
    superseded_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    superseded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = _updated_at()


class TenantWatchGroupAlerts(Base):
    """Alert settings for one follow group (a Floor watch list).

    No row means every update alerts. workers/list_alerts.py applies a row at
    send time; migration 20261106_list_alert_settings creates the table.
    """

    __tablename__ = "tenant_watch_group_alerts"
    __table_args__ = (CheckConstraint("mode IN ('all', 'stages', 'off')", name="ck_twga_mode"),)

    tenant_key: Mapped[str] = mapped_column(Text, primary_key=True)
    watchlist_id: Mapped[str] = mapped_column(Text, primary_key=True)
    mode: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'all'"))
    stages: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    campuses: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    excluded: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    updated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class TenantWatchDeletion(Base):
    """An owner-scoped deletion receipt. No list contents are retained."""

    __tablename__ = "tenant_watch_deletions"

    tenant_key: Mapped[str] = mapped_column(Text, primary_key=True)
    watchlist_id: Mapped[str] = mapped_column(Text, primary_key=True)
    deleted_by: Mapped[str] = mapped_column(Text, nullable=False)
    restore_token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)


class TenantWatchGroup(Base):
    """A follow group's own fields: goals, dismissed suggestions, skipped
    words and the app's copy of the group.

    No row means the group is only its follows. A row keeps an empty group
    alive. Migration 20261111_cc_sync_watch_groups creates the table.
    """

    __tablename__ = "tenant_watch_groups"
    __table_args__ = (
        CheckConstraint("jsonb_typeof(goals) = 'array'", name="ck_twg_goals_array"),
        CheckConstraint("jsonb_typeof(dismissed) = 'array'", name="ck_twg_dismissed_array"),
        CheckConstraint("jsonb_typeof(muted_terms) = 'array'", name="ck_twg_muted_array"),
    )

    tenant_key: Mapped[str] = mapped_column(Text, primary_key=True)
    watchlist_id: Mapped[str] = mapped_column(Text, primary_key=True)
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    goals: Mapped[list] = mapped_column(JSONB(), nullable=False, server_default=text("'[]'::jsonb"))
    dismissed: Mapped[list] = mapped_column(
        JSONB(), nullable=False, server_default=text("'[]'::jsonb")
    )
    muted_terms: Mapped[list] = mapped_column(
        JSONB(), nullable=False, server_default=text("'[]'::jsonb")
    )
    app_state: Mapped[dict | list | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    updated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Who made the group (migration 20261113_org_workspace); null for older rows.
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class AlertEvent(Base):
    """Unified alert outbox — bill-keyed, committee-keyed, or both.

    Bill-only events (status_changed, vote_recorded, hearing_scheduled):
    `bill_id` set, `committee_id` null. Committee-only events
    (agenda_posted): `committee_id` set, `bill_id` null. Mixed events
    (a bill referred to a tracked committee, etc.) may set both.

    Keying: legacy per-user rows carry `user_id`; tenant watch-subscription
    rows carry `tenant_key` + `subscription_item_id` (and a NULL user_id).
    """

    __tablename__ = "alert_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('status_changed', 'hearing_scheduled', "
            "'vote_recorded', 'refile_detected', 'agenda_posted', "
            "'action_added', 'amendment_filed', 'amendment_status_changed', "
            "'sponsor_changed', 'version_added', 'committee_referred', "
            "'agenda_changed', 'agenda_amendment', 'topic_match', "
            "'document_added', 'document_removed', 'document_revised', "
            "'agenda_published', 'agenda_revised', 'recommended_for_study', "
            "'important_action', 'fiscal_impact_posted', "
            "'watchlist_bill_added', 'new_bill_filed')",
            name="ck_alert_events_type",
        ),
        CheckConstraint(
            "bill_id IS NOT NULL OR committee_id IS NOT NULL OR "
            "(payload ? 'editorial_overlay_id' AND payload->>'target_type'='meeting' "
            "AND payload ? 'meeting_id') IS TRUE",
            name="ck_alert_events_scope",
        ),
        # Every event is keyed to a user (legacy per-user tracking) or a
        # tenant (stage-2 watch subscriptions) — never neither.
        CheckConstraint(
            "user_id IS NOT NULL OR tenant_key IS NOT NULL",
            name="ck_alert_events_keyed",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    seq: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        unique=True,
        server_default=text("nextval('alert_events_seq_seq')"),
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # Tenant-keyed events (watch subscriptions): the APP's tenant id — an
    # opaque key, deliberately NOT a FK to this repo's own tenants table.
    tenant_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    subscription_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenant_watch_subscriptions.id", ondelete="SET NULL"),
        nullable=True,
    )
    bill_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=True, index=True
    )
    committee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("committees.id", ondelete="CASCADE"), nullable=True, index=True
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = _created_at()
    dispatched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# ---------------------------------------------------------------------------
# Anomaly feed — surface the *weird*, not the calendar (panel-locked)
# ---------------------------------------------------------------------------


class Anomaly(Base):
    __tablename__ = "anomalies"

    id: Mapped[uuid.UUID] = _uuid_pk()
    jurisdiction: Mapped[str] = _jurisdiction()
    rule: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    surfaced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


# ---------------------------------------------------------------------------
# Roll-call votes
# ---------------------------------------------------------------------------


class RollCallVote(Base):
    __tablename__ = "roll_call_votes"
    __table_args__ = (
        UniqueConstraint(
            "bill_id", "chamber", "arkleg_rcs", name="uq_roll_call_votes_natural"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    bill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chamber: Mapped[str] = mapped_column(String(8), nullable=False)
    arkleg_rcs: Mapped[str] = mapped_column(String(32), nullable=False)
    vote_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    motion: Mapped[str | None] = mapped_column(Text, nullable=True)
    yeas: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    nays: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    non_voting: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    excused: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    legislator_votes: Mapped[list[LegislatorVote]] = relationship(
        back_populates="vote", cascade="all, delete-orphan"
    )


class LegislatorVote(Base):
    __tablename__ = "legislator_votes"
    __table_args__ = (
        PrimaryKeyConstraint("vote_id", "legislator_id"),
        CheckConstraint(
            "position IN ('Y', 'N', 'P', 'NV', 'E')",
            name="ck_legislator_votes_position",
        ),
    )

    vote_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("roll_call_votes.id", ondelete="CASCADE"), nullable=False
    )
    legislator_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("legislators.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    position: Mapped[str] = mapped_column(String(2), nullable=False)
    created_at: Mapped[datetime] = _created_at()

    vote: Mapped[RollCallVote] = relationship(back_populates="legislator_votes")


# Allowed values for committee_actions (B-08 / StateGov F-123). Stored as
# String + named CHECK constraints, never native PG enums.
COMMITTEE_MOTION_TYPES = (
    "do_pass", "do_pass_as_amended", "do_not_pass", "amend", "refer",
    "defer", "withdraw", "table", "expunge", "reconsider",
)
COMMITTEE_OUTCOMES = ("passed", "failed", "deferred", "withdrawn", "other")
COMMITTEE_VOTE_TYPES = ("roll_call", "voice", "unanimous")


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


class CommitteeAction(Base):
    """A committee motion and its outcome, extracted from a hearing transcript.

    Derived data: every row cites the transcript segments it came from
    (`cited_segs`, transcript `idx` values) and passed the media grounding gate
    (`legtrack_media.ai_content.committee_actions`). `hearing_id` is the
    platform hearing (`scheduled_meetings.id`). `bill_id` is the measure
    number ("HB1001") scoped by `session_code`, so a bill page never shows a
    same-numbered bill's actions from another session. Rows for a hearing are
    replaced as a set on each extraction run (`committee_votes.save_committee_actions`).
    """

    __tablename__ = "committee_actions"
    __table_args__ = (
        Index("ix_committee_actions_bill_date", "bill_id", "action_date"),
        CheckConstraint(
            f"motion_type IN ({_sql_in(COMMITTEE_MOTION_TYPES)})",
            name="ck_committee_actions_motion_type",
        ),
        CheckConstraint(
            f"outcome IN ({_sql_in(COMMITTEE_OUTCOMES)})",
            name="ck_committee_actions_outcome",
        ),
        CheckConstraint(
            f"vote_type IS NULL OR vote_type IN ({_sql_in(COMMITTEE_VOTE_TYPES)})",
            name="ck_committee_actions_vote_type",
        ),
        CheckConstraint(
            "(yeas IS NULL OR yeas >= 0) AND (nays IS NULL OR nays >= 0)",
            name="ck_committee_actions_counts",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    hearing_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    bill_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    session_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    committee_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    action_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    motion_type: Mapped[str] = mapped_column(String(32), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    vote_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    yeas: Mapped[int | None] = mapped_column(Integer, nullable=True)
    nays: Mapped[int | None] = mapped_column(Integer, nullable=True)
    named_nays: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'"), default=list
    )
    start_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cited_segs: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, server_default=text("'{}'"), default=list
    )
    created_at: Mapped[datetime] = _created_at()


class MoneyWatchCache(Base):
    """One cached Arkansas Watch API record, keyed by its canonical upstream
    path (money/watch.py). Derived data: Arkansas Watch is the system of
    record. `fetched_at` is when the core last pulled it from upstream."""

    __tablename__ = "money_watch_cache"

    path: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[dict | list] = mapped_column(JSONB, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class MoneyLegislatorFiler(Base):
    """A legislator's Arkansas Watch Candidate filer, as resolved by
    money/match.py. `filer_id` NULL means no confident match: the money
    surface hides for that member rather than guess."""

    __tablename__ = "money_legislator_filers"

    legislator_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("legislators.id", ondelete="CASCADE"), primary_key=True
    )
    filer_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    filer_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(8), nullable=True)
    alternates: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    matched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ---------------------------------------------------------------------------
# Core AI content (specs/core-ai-content.md)
# ---------------------------------------------------------------------------


class AiSpend(Base):
    """One row per paid model call (or failed attempt) for a core AI feature.

    The weekly budget is the sum of `cost_usd` for the feature since Monday
    00:00 America/Chicago (ai/budget.py). Failed calls are logged too, with
    `ok=false`, so the ops status can say a feature is failing.
    """

    __tablename__ = "ai_spend"

    id: Mapped[uuid.UUID] = _uuid_pk()
    feature: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cost_usd: Mapped[float] = mapped_column(
        Numeric(12, 6), nullable=False, server_default="0"
    )
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    completion_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    # What the call was for, e.g. "bill_version:<uuid>" or "search:<cache key>".
    ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()


class BillSummary(Base):
    """The cited AI summary of ONE bill text version.

    status: 'ok' (sentences + citations to show), 'none' (the model could not
    write a fully cited summary, so nothing is shown and we do not pay again for
    the same text), 'error' (a failed attempt; retried after `retry_after`).
    `source_sha256` is the sha of the version text the summary was written
    from: a re-extracted text with different bytes gets a new summary.
    """

    __tablename__ = "bill_summaries"
    __table_args__ = (
        UniqueConstraint("bill_version_id", name="uq_bill_summaries_version"),
        CheckConstraint(
            "status IN ('ok', 'none', 'error')", name="ck_bill_summaries_status"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    bill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    bill_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bill_versions.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    sentences: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    citations: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(16), nullable=False)
    cost_usd: Mapped[float] = mapped_column(
        Numeric(12, 6), nullable=False, server_default="0"
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    generated_at: Mapped[datetime] = _created_at()
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class SearchSummary(Base):
    """Cache of cited search summaries, keyed by the normalized search.

    status 'ok' carries the payload; 'none' records that the results could not
    support a cited summary, so the same search does not pay twice.
    """

    __tablename__ = "search_summaries"

    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    query: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
