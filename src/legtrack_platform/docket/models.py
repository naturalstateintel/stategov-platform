"""Local-government schema for The Docket (city, county, school board).

Every fact row carries a ``source_id`` pointing at ``local_source_documents``,
the page or PDF it was read from. Nothing here is typed in by hand: rows are
written only by the collectors in ``docket.collectors``.

State legislators are NOT copied here. The state House and Senate exist as
``local_bodies`` rows so the API can group them, but their members are read
from the platform ``legislators`` table.

Outcomes: an agenda item with no ``local_outcomes`` row is "scheduled" (meeting
in the future) or "not_posted" (meeting in the past). Those two states are
computed at read time and never stored.

Reconciliation: when a collector re-reads a source and a stored value changes,
the old and new values go to ``local_change_log`` (repo reconciliation policy).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    event,
    select,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, column_property, mapped_column

from ..db import Base
from ..models import _created_at, _updated_at, _uuid_pk


def _source_fk(nullable: bool = True) -> Mapped[uuid.UUID | None]:
    return mapped_column(
        ForeignKey("local_source_documents.id", ondelete="SET NULL"),
        nullable=nullable,
        index=True,
    )


class LocalSourceDocument(Base):
    __tablename__ = "local_source_documents"

    id: Mapped[uuid.UUID] = _uuid_pk()
    url: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # agenda | agenda_packet | minutes | video | roster | boundary | official_record
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    publisher: Mapped[str | None] = mapped_column(String(160), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # pdf_text | ocr | html | None
    text_method: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Last time the content hash changed (first seen when it never has).
    # retrieved_at is the last time it was checked.
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The PDF's own CreationDate metadata, when it has one.
    file_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class LocalJurisdiction(Base):
    __tablename__ = "local_jurisdictions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # city | county | schools | state
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    geoid: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source_id: Mapped[uuid.UUID | None] = _source_fk()
    created_at: Mapped[datetime] = _created_at()


class LocalBody(Base):
    __tablename__ = "local_bodies"

    id: Mapped[uuid.UUID] = _uuid_pk()
    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    jurisdiction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_jurisdictions.id", ondelete="CASCADE"), nullable=False
    )
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    # city_council | planning_commission | quorum_court | school_board |
    # state_house | state_senate
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    short_name: Mapped[str] = mapped_column(String(64), nullable=False)
    schedule_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    website_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    video_channel_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    seat_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # {agendas, minutes, named_votes, video, note}
    coverage: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # Boundary layer whose features are this body's seats (city_ward, ...).
    seat_layer: Mapped[str | None] = mapped_column(String(24), nullable=True)
    roster_source_id: Mapped[uuid.UUID | None] = _source_fk()
    # Freshness, written by the ingester after each check of this body's sources.
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # ok | partial (some documents failed) | failed (the check did not finish)
    check_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    check_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Last time a check found a new or changed document.
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Last check that finished (ok or partial); the ledger's dark rule reads it.
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # {minutes: Lag | None, agenda: Lag | None, next_minutes: {...} | None}, see freshness.py
    typical_lags: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # [{topic, text, source_url}]: how to take part, only as a source states it
    participation: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


# Registry fields from the YAML files (docket/registry/<county>.yaml), written by
# ingest.ensure_registry. They sit in shadow tables beside local_jurisdictions and
# local_bodies, not in them: the API lists bodies in table order, so rewriting
# every body row would reorder bodies of the same kind (Square statewide WS2).
# No API reads them yet. docs/docket-registry-yaml.md describes each field.


class LocalJurisdictionRegistry(Base):
    __tablename__ = "local_jurisdiction_registry"

    jurisdiction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_jurisdictions.id", ondelete="CASCADE"), primary_key=True
    )
    # Registry file the row came from (pope.yaml, _state.yaml).
    registry_file: Mapped[str] = mapped_column(String(64), nullable=False)
    # city | town | county | school_district | charter | water_system |
    # special_district | state
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    county_fips: Mapped[str | None] = mapped_column(String(5), nullable=True)
    # Census class code (C1, H1, ...) as the cited Census file gives it.
    census_class: Mapped[str | None] = mapped_column(String(2), nullable=True)
    # {office, email, phone, url, source_url}: the government's public office.
    public_contact: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    updated_at: Mapped[datetime] = _updated_at()


class LocalBodyRegistry(Base):
    __tablename__ = "local_body_registry"

    body_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_bodies.id", ondelete="CASCADE"), primary_key=True
    )
    registry_file: Mapped[str] = mapped_column(String(64), nullable=False)
    # Ingest tier A | B; None for bodies another platform job collects.
    tier: Mapped[str | None] = mapped_column(String(1), nullable=True)
    # online | request | both | none; None while not yet researched.
    records_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # live | records_request | not_yet | nothing_online | unknown
    coverage_state: Mapped[str] = mapped_column(String(24), nullable=False)
    # {state, reason, expires_on}: a human-set state that wins until it expires.
    coverage_override: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # {meets, schedule, source_url, expected_days}: how often the body meets.
    cadence: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # {office, request_tier, channel, email, phone, portal_url, source_url}
    custodian: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Value of the seat layer's government attribute that names this body.
    seat_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = _updated_at()


class LocalBodySource(Base):
    """One public source a body's records are read from, from the registry YAML.

    ``enabled`` is false for every row until the source scheduler (WS4) reads
    them; today's collectors keep their own settings, so these rows change
    nothing.
    """

    __tablename__ = "local_body_sources"
    __table_args__ = (UniqueConstraint("body_id", "key", name="uq_local_body_sources_body_key"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    body_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_bodies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    key: Mapped[str] = mapped_column(String(48), nullable=False)
    # [agenda, minutes, packet, journal, roster, video, participation, votes]
    roles: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    platform: Mapped[str | None] = mapped_column(String(32), nullable=True)
    adapter: Mapped[str | None] = mapped_column(String(32), nullable=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # Ingest step (or "platform:<job>") that reads this source today.
    collector: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Filled by the adapter runner and politeness layer later, never by YAML.
    adapter_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cadence_class: Mapped[str | None] = mapped_column(String(24), nullable=True)
    politeness_bucket: Mapped[str | None] = mapped_column(String(128), nullable=True)
    next_check_due: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    registry_file: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class LocalPhotoCopy(Base):
    """Our copy of a member photo a person approved (docket/photos.py).

    Keyed by the SHA-256 the reviewer saw: a row holds exactly those bytes and
    nothing else, and ``GET /api/docket/photos/{sha256}.{ext}`` serves them.
    The daily re-check fetches ``origin_url`` again; a different image there is
    flagged for review (``check_status`` "changed") and never replaces the
    approved copy.
    """

    __tablename__ = "local_photo_copies"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    content_type: Mapped[str] = mapped_column(String(32), nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, deferred=True)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    origin_url: Mapped[str] = mapped_column(Text, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The last re-check of origin_url: "same" | "changed" | "failed".
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    check_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    check_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    check_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When the origin first served different bytes; cleared once it serves
    # the approved bytes again.
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class LocalMember(Base):
    __tablename__ = "local_members"
    __table_args__ = (UniqueConstraint("body_id", "name_key", name="uq_local_members_body_name"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    body_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_bodies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Lowercased last name, the form minutes use ("Mr. Keller").
    name_key: Mapped[str] = mapped_column(String(64), nullable=False)
    full_name: Mapped[str] = mapped_column(String(160), nullable=False)
    role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ward | jp_district | school_zone | at_large | None (unknown)
    seat_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    seat_number: Mapped[str | None] = mapped_column(String(16), nullable=True)
    seat_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    party: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # "elected" | "appointed" | None; set only when a source states it
    selection: Mapped[str | None] = mapped_column(String(16), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    source_id: Mapped[uuid.UUID | None] = _source_fk()
    # An official portrait from the body's own roster page, paired by the name
    # printed next to it and approved by a person (docket/photos.py). The
    # source is that roster page.
    photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    photo_source_id: Mapped[uuid.UUID | None] = _source_fk()
    # Our verified copy of that photo (LocalPhotoCopy), which the API serves
    # in place of photo_url. Null until the copy is made.
    photo_sha256: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("local_photo_copies.sha256", ondelete="SET NULL"), nullable=True
    )
    photo_content_type: Mapped[str | None] = column_property(
        select(LocalPhotoCopy.content_type)
        .where(LocalPhotoCopy.sha256 == photo_sha256)
        .scalar_subquery()
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class LocalMeeting(Base):
    __tablename__ = "local_meetings"
    __table_args__ = (
        UniqueConstraint("body_id", "external_key", name="uq_local_meetings_body_key"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    body_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_bodies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Stable id from the source (AgendaCenter file id, BoardBook meeting id,
    # Pope calendar id).
    external_key: Mapped[str] = mapped_column(String(64), nullable=False)
    title_as_posted: Mapped[str] = mapped_column(Text, nullable=False)
    meeting_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    time_known: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # scheduled | held | cancelled. "held" is set only when the source says so
    # (minutes or a video exist); otherwise the API derives it from the date.
    status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    location: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    agenda_source_id: Mapped[uuid.UUID | None] = _source_fk()
    minutes_source_id: Mapped[uuid.UUID | None] = _source_fk()
    # Contract Video object minus source_id (video_source_id below).
    video: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    video_source_id: Mapped[uuid.UUID | None] = _source_fk()
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class LocalAgendaItem(Base):
    __tablename__ = "local_agenda_items"
    __table_args__ = (
        UniqueConstraint("meeting_id", "item_key", name="uq_local_items_meeting_key"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    item_key: Mapped[str] = mapped_column(String(64), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    section: Mapped[str | None] = mapped_column(Text, nullable=True)
    number: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # action | public_hearing | info | procedural
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    title_as_posted: Mapped[str] = mapped_column(Text, nullable=False)
    text_as_posted: Mapped[str | None] = mapped_column(Text, nullable=True)
    sponsor_as_written: Mapped[str | None] = mapped_column(Text, nullable=True)
    case_numbers: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # [{amount_cents, as_written, context}]
    money: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # {name, address, lat, lng, geocoded}
    location: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    plain_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    plain_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ai_from_source | as_posted | None (not processed yet)
    plain_method: Mapped[str | None] = mapped_column(String(16), nullable=True)
    plain_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    plain_input_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Hash of the posted title and text the plain text was written from; a
    # rewrite happens only when it changes (summarize.source_sha).
    plain_source_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    plain_generated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Set when the posted title, text, kind or anything a derived title reads
    # changes (see the listener below); the summary step reads dirty items plus
    # a rotating sample of clean ones, and clears the flag once an item's
    # plain text is final.
    plain_dirty: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    plain_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    source_id: Mapped[uuid.UUID | None] = _source_fk()
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


# Fields the plain title is written from (the AI rewrite, or the derived title).
PLAIN_INPUTS = ("title_as_posted", "text_as_posted", "kind", "money", "section", "number")


def _mark_plain_dirty(target, value, oldvalue, initiator):
    if value != oldvalue:
        target.plain_dirty = True
        # A change is new work: it is read next run even if the item was just
        # checked (an item waiting for a missing key is otherwise skipped for
        # DOCKET_SUMMARY_RETRY_HOURS).
        target.plain_checked_at = None
    return value


for _name in PLAIN_INPUTS:
    event.listen(getattr(LocalAgendaItem, _name), "set", _mark_plain_dirty, retval=True)


class LocalOutcome(Base):
    __tablename__ = "local_outcomes"

    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_agenda_items.id", ondelete="CASCADE"), primary_key=True
    )
    # passed | failed | tabled | withdrawn | no_vote | see_source
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    # named | tally | unanimous | voice | None
    vote_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    yes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    abstain: Mapped[int | None] = mapped_column(Integer, nullable=True)
    absent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decided_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    as_written: Mapped[str | None] = mapped_column(Text, nullable=True)
    # minutes | agenda | official_record | video
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_id: Mapped[uuid.UUID | None] = _source_fk()
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class LocalRollCallVote(Base):
    __tablename__ = "local_roll_call_votes"
    __table_args__ = (UniqueConstraint("item_id", "name", name="uq_local_roll_call_item_name"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_agenda_items.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("local_members.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Name exactly as the source prints it ("Mr. Keller").
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    position: Mapped[str] = mapped_column(String(16), nullable=False)
    source_id: Mapped[uuid.UUID | None] = _source_fk()
    created_at: Mapped[datetime] = _created_at()


class LocalBoundary(Base):
    __tablename__ = "local_boundaries"
    __table_args__ = (UniqueConstraint("layer", "key", name="uq_local_boundaries_layer_key"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    # zcta | city | county | school_district | state_house | state_senate |
    # city_ward | jp_district | school_zone
    layer: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    # Unique within the layer: GEOID for Census layers, "<city>:<n>" etc.
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    number: Mapped[str | None] = mapped_column(String(16), nullable=True)
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    # GeoJSON geometry (Polygon or MultiPolygon), lng/lat, simplified.
    geometry: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # [min_lng, min_lat, max_lng, max_lat]
    bbox: Mapped[list] = mapped_column(JSONB, nullable=False)
    properties: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    source_id: Mapped[uuid.UUID | None] = _source_fk()
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class LocalZipCoverage(Base):
    __tablename__ = "local_zip_coverage"
    __table_args__ = (PrimaryKeyConstraint("zip", "jurisdiction_id"),)

    zip: Mapped[str] = mapped_column(String(5), nullable=False)
    jurisdiction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("local_jurisdictions.id", ondelete="CASCADE"), nullable=False
    )
    # Share of the zip's area inside the jurisdiction, 0..1, from boundaries.
    share: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = _created_at()


class LocalChangeLog(Base):
    __tablename__ = "local_change_log"

    id: Mapped[uuid.UUID] = _uuid_pk()
    table_name: Mapped[str] = mapped_column(String(48), nullable=False)
    row_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    field: Mapped[str] = mapped_column(String(64), nullable=False)
    old_value: Mapped[object | None] = mapped_column(JSONB, nullable=True)
    new_value: Mapped[object | None] = mapped_column(JSONB, nullable=True)
    source_id: Mapped[uuid.UUID | None] = _source_fk()
    changed_at: Mapped[datetime] = _created_at()


class LocalCrawlHost(Base):
    """Per-host state of the polite fetch layer (docket/polite.py): robots.txt,
    the circuit breaker, today's request count, and a kill switch (``paused``;
    the row with host "*" pauses every host)."""

    __tablename__ = "local_crawl_hosts"

    host: Mapped[str] = mapped_column(String(255), primary_key=True)
    robots_txt: Mapped[str | None] = mapped_column(Text, nullable=True)
    robots_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    robots_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    breaker_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    breaker_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_failure_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    blocked_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    needs_human: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    day: Mapped[date | None] = mapped_column(Date, nullable=True)
    day_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = _updated_at()


class LocalGeocodeCache(Base):
    """Census geocoder answers for addresses posted on agendas. Keyed by a hash
    of the normalized address; the address itself is never stored."""

    __tablename__ = "local_geocode_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    matched: Mapped[bool] = mapped_column(Boolean, nullable=False)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    zip: Mapped[str | None] = mapped_column(String(10), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class LocalJob(Base):
    """One job in The Square's queue (docket/jobs.py, statewide WS4).

    Workers claim due jobs with SELECT ... FOR UPDATE SKIP LOCKED. A job whose
    ``buckets`` overlap a running job's waits, so no politeness bucket (host or
    platform) has two jobs at once. At most one queued or running job per
    ``key`` (a partial unique index). Read only while DOCKET_JOB_QUEUE=1.
    """

    __tablename__ = "local_jobs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # check_source | fetch_doc | ocr_doc | extract_meeting | summarize_batch |
    # geocode | records_request_due | records_followup_due
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    key: Mapped[str] = mapped_column(String(160), nullable=False)
    # The ingest step a check_source job runs (ingest.STEP_BODY, "boundaries", "photos").
    step: Mapped[str | None] = mapped_column(String(64), nullable=True)
    body_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("local_bodies.id", ondelete="CASCADE"), nullable=True
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("local_body_sources.id", ondelete="SET NULL"), nullable=True
    )
    buckets: Mapped[list[str]] = mapped_column(ARRAY(String(128)), nullable=False, default=list)
    cadence_class: Mapped[str | None] = mapped_column(String(24), nullable=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # queued | running | done | failed | cancelled
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    locked_by: Mapped[str | None] = mapped_column(String(96), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # ok | partial | failed: the check's own result, as ingest.checked records it.
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Small counts only (the step's stats).
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class LocalSourceCheck(Base):
    """One finished check of a body's sources (plan 2.2), written by the job
    queue. A check of an ingest step covers all of that step's sources, so
    ``source_id`` is null and the request counts are the step's; ``etag`` and
    ``last_modified`` are filled only by single-source checks (WS7 adapters)."""

    __tablename__ = "local_source_checks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("local_jobs.id", ondelete="SET NULL"), nullable=True
    )
    body_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("local_bodies.id", ondelete="CASCADE"), nullable=True
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("local_body_sources.id", ondelete="SET NULL"), nullable=True
    )
    step: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    # ok | partial | failed
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # paused | robots | breaker | daily_cap | http_4xx | http_5xx | timeout |
    # unreachable | error (null when the check finished)
    failure_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # The highest HTTP status the check saw.
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    not_modified: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    from_cache: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status_counts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    etag: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_modified: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_docs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    changed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
