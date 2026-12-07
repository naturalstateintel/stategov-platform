"""The grounded extractor's two shapes.

``Raw*`` is what a model must return: strict JSON, unknown keys refused. Every
fact carries the words it was read from (``quote``) and the page it says they
are on. A model never supplies a character offset; the checker finds the quote
in the stored text and writes the offset itself.

``Checked*`` is what the checker keeps: each fact that passed, with the exact
slice of the stored text it stands on (``Grounding``), and the ``method`` that
read it. A fact that failed is ``None`` here and a ``ReviewItem`` explains why.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# The outcome statuses the API already serves (models.LocalOutcome.status),
# minus see_source, which only a parser that gave up writes.
Status = Literal["passed", "failed", "tabled", "postponed", "withdrawn", "continued", "no_vote"]
VoteKind = Literal["named", "tally", "unanimous", "voice"]
MeetingKind = Literal["regular", "special", "work_session", "hearing", "other"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


# Each shape puts its quote first: a model copies the words, then reads the
# facts out of what it just copied. With the names first, a local model
# answered named votes with empty lists.


class RawVote(_Strict):
    quote: str
    page: int | None = None
    kind: VoteKind
    yes: list[str] = Field(default_factory=list)
    no: list[str] = Field(default_factory=list)
    abstain: list[str] = Field(default_factory=list)
    absent: list[str] = Field(default_factory=list)
    yes_count: int | None = None
    no_count: int | None = None
    abstain_count: int | None = None
    absent_count: int | None = None


class RawMotion(_Strict):
    quote: str
    page: int | None = None
    mover: str | None = None
    seconder: str | None = None
    result: Status
    vote: RawVote | None = None


class RawOutcome(_Strict):
    quote: str
    page: int | None = None
    status: Status
    # Index into the item's motions of the motion that decided it.
    motion: int | None = None


class RawItem(_Strict):
    item_key: str | None = None
    title_quote: str | None = None
    page: int | None = None
    motions: list[RawMotion] = Field(default_factory=list)
    outcome: RawOutcome | None = None


class RawAttendance(_Strict):
    quote: str
    page: int | None = None
    present: list[str] = Field(default_factory=list)
    absent: list[str] = Field(default_factory=list)


class RawMeeting(_Strict):
    date_quote: str | None = None
    page: int | None = None
    meeting_date: str | None = None  # YYYY-MM-DD
    attendance: RawAttendance | None = None


class RawExtraction(_Strict):
    meeting: RawMeeting | None = None
    items: list[RawItem] = Field(default_factory=list)


def output_schema() -> dict:
    """The JSON Schema a model is held to (llama.cpp turns it into a grammar;
    OpenRouter passes it as ``response_format.json_schema``)."""
    return RawExtraction.model_json_schema()


# ---------------------------------------------------------------------------
# Checked facts
# ---------------------------------------------------------------------------


class Grounding(BaseModel):
    """Where a fact stands in the stored text: ``text[start:end] == quote``."""

    quote: str
    page: int | None
    start: int
    end: int
    # "exact": the model's quote is in the text as written. "whitespace": it
    # matched once runs of spaces and line breaks were read as one space; the
    # quote kept here is still the stored text's own slice.
    match: Literal["exact", "whitespace"]


class CheckedVote(BaseModel):
    kind: VoteKind
    yes: list[str]
    no: list[str]
    abstain: list[str]
    absent: list[str]
    yes_count: int | None
    no_count: int | None
    abstain_count: int | None
    absent_count: int | None
    grounding: Grounding
    method: str


class CheckedMotion(BaseModel):
    mover: str | None
    seconder: str | None
    # None when the motion's quote has no words for the result the model gave.
    result: Status | None
    grounding: Grounding
    vote: CheckedVote | None
    method: str


class CheckedOutcome(BaseModel):
    status: Status
    grounding: Grounding
    vote: CheckedVote | None
    method: str


class CheckedItem(BaseModel):
    item_key: str | None
    title: Grounding | None
    motions: list[CheckedMotion]
    outcome: CheckedOutcome | None
    method: str


class CheckedAttendance(BaseModel):
    present: list[str]
    absent: list[str]
    grounding: Grounding
    method: str


class CheckedDate(BaseModel):
    value: str
    grounding: Grounding
    method: str


class ReviewItem(BaseModel):
    """One rejected fact, in the shape of plan 4.3's ``local_review_items``."""

    kind: Literal["checker_reject"] = "checker_reject"
    body_slug: str
    document_sha256: str | None
    # item | item_key | item_title | motion | motion_result | mover | seconder |
    # outcome | vote | date | attendance | call
    fact: str
    item_key: str | None
    reason: str
    payload: dict
    status: Literal["open"] = "open"


class Usage(BaseModel):
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    seconds: float = 0.0


class MeetingRecord(BaseModel):
    """One document read for one meeting. Only checked facts are here."""

    body_slug: str
    document_id: str
    document_sha256: str | None
    meeting_id: str | None
    meeting_date: CheckedDate | None
    attendance: CheckedAttendance | None
    items: list[CheckedItem]
    review: list[ReviewItem]
    method: str
    pages_read: list[int]
    pages_total: int
    proposed: dict[str, int]
    rejected: dict[str, int]
    usage: Usage
    errors: list[str] = Field(default_factory=list)
