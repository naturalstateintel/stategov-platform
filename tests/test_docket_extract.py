"""The grounded extractor (statewide WS6): the deterministic checker, the key
and flag guards, one extraction end to end against a fake model, and the
shadow eval's corpus loader and comparison.

No model is called: the model is httpx.MockTransport.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import ingest
from legtrack_platform.docket.extract import eval as shadow
from legtrack_platform.docket.extract.checker import (
    CheckContext,
    TextIndex,
    audit,
    check_chunk,
    name_in,
    vote_problems,
)
from legtrack_platform.docket.extract.grounded import (
    BodyContext,
    ExtractDisabledError,
    GroundedExtractor,
    KnownItem,
    ModelClient,
    ModelConfig,
    StoredDoc,
    _Merge,
    plan_chunks,
)
from legtrack_platform.docket.extract.prompt import PROMPT_SHA
from legtrack_platform.docket.extract.schema import RawExtraction, RawVote
from legtrack_platform.docket.models import (
    LocalAgendaItem,
    LocalMeeting,
    LocalOutcome,
    LocalRollCallVote,
    LocalSourceDocument,
)

from .conftest import TEST_DB_URL

METHOD = "llm:test-model@abc123"

TEXT = (
    "CITY OF EXAMPLE\nMinutes of the Regular Meeting\nMarch 3, 2026\n\n"
    "Present: Smith, Jones, Lee, Park. Absent: Cole.\n"
    "\f"
    "Item 4. Ordinance 2026-01 rezoning\nMain Street.\n"
    "Alderman Smith moved to adopt the ordinance, seconded by Alderman Jones.\n"
    "Roll call: Yeas: Smith, Jones, Lee. Nays: Park. Motion carried 3-1.\n"
)
INDEX = TextIndex(TEXT)
ALL = [(0, len(TEXT))]
VOTE_QUOTE = "Roll call: Yeas: Smith, Jones, Lee. Nays: Park. Motion carried 3-1."


def ctx(seats: int | None = 5) -> CheckContext:
    return CheckContext(
        body_slug="example-council",
        document_sha256="sha",
        known_keys={"item:4"},
        seat_count=seats,
        method=METHOD,
    )


def good(**changes) -> dict:
    vote = {
        "kind": "named",
        "yes": ["Smith", "Jones", "Lee"],
        "no": ["Park"],
        "quote": VOTE_QUOTE,
        "page": 2,
    }
    vote.update(changes.pop("vote", {}))
    motion = {
        "quote": "Alderman Smith moved to adopt the ordinance, seconded by Alderman Jones.\n"
        + VOTE_QUOTE,
        "page": 2,
        "mover": "Smith",
        "seconder": "Jones",
        "result": "passed",
        "vote": vote,
    }
    motion.update(changes.pop("motion", {}))
    outcome = {"status": "passed", "quote": "Motion carried 3-1.", "page": 2, "motion": 0}
    outcome.update(changes.pop("outcome", {}))
    item = {
        "item_key": "item:4",
        "title_quote": "Ordinance 2026-01 rezoning Main Street.",
        "page": 2,
        "motions": [motion],
        "outcome": outcome,
    }
    item.update(changes.pop("item", {}))
    meeting = {
        "meeting_date": "2026-03-03",
        "date_quote": "Minutes of the Regular Meeting\nMarch 3, 2026",
        "page": 1,
        "attendance": {
            "present": ["Smith", "Jones", "Lee", "Park"],
            "absent": ["Cole"],
            "quote": "Present: Smith, Jones, Lee, Park. Absent: Cole.",
            "page": 1,
        },
    }
    meeting.update(changes.pop("meeting", {}))
    assert not changes
    return {"meeting": meeting, "items": [item]}


def check(raw: dict, seats: int | None = 5, spans=ALL):
    return check_chunk(RawExtraction.model_validate(raw), INDEX, spans, ctx(seats))


# ---------------------------------------------------------------------------
# Finding quotes
# ---------------------------------------------------------------------------


def test_a_quote_is_found_where_it_is_and_kept_as_the_stored_slice():
    g = INDEX.locate("Motion carried 3-1.", spans=ALL)
    assert g is not None and g.match == "exact"
    assert TEXT[g.start : g.end] == g.quote == "Motion carried 3-1."
    assert g.page == 2
    # A quote that crosses a line break matches once whitespace runs are read
    # as one space; the kept quote is still the stored text's own slice.
    g = INDEX.locate("Ordinance 2026-01 rezoning Main Street.", spans=ALL)
    assert g is not None and g.match == "whitespace"
    assert g.quote == "Ordinance 2026-01 rezoning\nMain Street."
    assert TEXT[g.start : g.end] == g.quote


def test_a_word_hyphenated_across_a_line_reads_as_one_word():
    t = 'voted "aye", Directors Holliday, Dobbs-\n      Smith and Webb, total 3.'
    idx = TextIndex(t)
    g = idx.locate("Directors Holliday, Dobbs-Smith and Webb", spans=[(0, len(t))])
    assert g is not None and g.match == "whitespace"
    assert g.quote == "Directors Holliday, Dobbs-\n      Smith and Webb"
    assert name_in("Dobbs-Smith", g.quote)
    # Only at a line end: "5- 0" on one line is not "5-0".
    assert TextIndex("carried 5- 0 today").locate("carried 5-0 today", spans=[(0, 18)]) is None


def test_a_quote_not_in_the_text_or_not_shown_is_not_found():
    assert INDEX.locate("Motion carried 4-0.", spans=ALL) is None  # not printed
    assert INDEX.locate("motion carried 3-1.", spans=ALL) is None  # case matters
    assert INDEX.locate("3-1.", spans=ALL) is None  # too short to anchor
    page1 = [INDEX.page_span(1)]
    assert INDEX.locate("Motion carried 3-1.", spans=page1) is None  # not shown


def test_a_hinted_page_wins_among_several_places():
    t = "Motion carried.\n\fMotion carried.\n"
    idx = TextIndex(t)
    assert idx.locate("Motion carried.", spans=[(0, len(t))], page=2).page == 2
    assert idx.locate("Motion carried.", spans=[(0, len(t))]).page == 1


# ---------------------------------------------------------------------------
# The checker
# ---------------------------------------------------------------------------


def test_a_well_grounded_extraction_is_kept_whole_and_passes_audit():
    out = check(good())
    assert not out.review and not out.rejected
    assert out.meeting_date.value == "2026-03-03"
    assert out.attendance.present == ["Smith", "Jones", "Lee", "Park"]
    (it,) = out.items
    assert it.item_key == "item:4" and it.method == METHOD
    (mo,) = it.motions
    assert (mo.mover, mo.seconder, mo.result) == ("Smith", "Jones", "passed")
    assert it.outcome.status == "passed"
    assert it.outcome.vote.yes == ["Smith", "Jones", "Lee"] and it.outcome.vote.no == ["Park"]
    for g in (it.title, mo.grounding, it.outcome.grounding, it.outcome.vote.grounding):
        assert TEXT[g.start : g.end] == g.quote


def test_a_name_not_in_the_vote_quote_rejects_the_vote_and_nothing_else():
    out = check(good(vote={"yes": ["Smith", "Jones", "Lee", "Cole"]}))
    (it,) = out.items
    assert it.motions[0].vote is None and it.outcome.vote is None
    assert it.outcome.status == "passed"  # the outcome stands on its own quote
    (rv,) = out.review
    assert (rv.fact, rv.reason) == ("vote", "name_not_in_quote:yes:Cole")
    assert rv.status == "open" and rv.kind == "checker_reject"


def test_a_paraphrased_quote_becomes_null_and_a_review_item():
    out = check(good(outcome={"quote": "The motion carried three to one."}))
    (it,) = out.items
    assert it.outcome is None
    assert [(r.fact, r.reason) for r in out.review] == [("outcome", "quote_not_found")]


def test_a_status_needs_words_for_it_in_its_quote():
    out = check(good(outcome={"status": "failed"}, motion={"result": "tabled"}))
    (it,) = out.items
    assert it.outcome is None
    assert it.motions[0].result is None
    reasons = {(r.fact, r.reason) for r in out.review}
    assert reasons == {
        ("outcome", "no_words_for_status:failed"),
        ("motion_result", "no_words_for_status:tabled"),
    }


def test_a_motion_result_may_stand_on_its_vote_quote():
    # "A motion was made by Smith, seconded by Jones." then the roll call.
    out = check(
        good(
            motion={
                "quote": "Alderman Smith moved to adopt the ordinance, seconded by Alderman Jones."
            }
        )
    )
    (mo,) = out.items[0].motions
    assert mo.result == "passed" and mo.vote is not None
    assert not out.review
    out = check(
        good(
            motion={
                "quote": "Alderman Smith moved to adopt the ordinance, seconded by Alderman Jones.",
                "vote": None,
            }
        )
    )
    assert out.items[0].motions[0].result is None
    assert out.review[0].fact == "motion_result"


def test_a_result_that_stood_on_a_refused_vote_is_refused_with_it():
    # The vote passes when its chunk is read (no attendance yet), then fails
    # once a later chunk shows only three members present.
    raw = good(
        motion={
            "quote": "Alderman Smith moved to adopt the ordinance, seconded by Alderman Jones."
        },
        meeting={"attendance": None},
    )
    out = check(raw)
    assert out.items[0].motions[0].result == "passed"
    merged = _Merge(items=out.items)
    attendance = check(
        good(
            meeting={
                "attendance": {
                    "present": ["Smith", "Jones", "Lee"],
                    "absent": [],
                    "quote": "Present: Smith, Jones, Lee",
                    "page": 1,
                }
            }
        )
    ).attendance
    GroundedExtractor._recheck_votes(None, merged, attendance, BODY, DOC)
    (mo,) = merged.items[0].motions
    assert mo.vote is None and mo.result is None
    assert merged.items[0].outcome.vote is None
    assert {r.reason for r in merged.review} == {
        "more_votes_than_present:3",
        "result_stood_on_refused_vote",
    }
    record = _record(out)
    record.items = merged.items
    record.attendance = attendance
    assert audit(record, TEXT, seat_count=5) == []


def test_a_mover_not_in_the_motion_quote_is_dropped():
    out = check(good(motion={"mover": "Cole"}))
    (mo,) = out.items[0].motions
    assert mo.mover is None and mo.seconder == "Jones"
    assert out.review[0].reason == "name_not_in_quote:Cole"


def test_vote_counts_must_fit_the_names_the_print_the_seats_and_the_room():
    def problems(seats=None, present=None, **v):
        vote = RawVote.model_validate({"kind": "tally", "quote": "q", **v})
        return vote_problems(
            vote, v.get("quote", "Motion carried 6-0."), seat_count=seats, present=present
        )

    assert problems(yes_count=6, no_count=0) == []
    assert problems(yes_count=6, no_count=0, seats=5) == ["more_votes_than_seats:6>5"]
    assert problems(yes_count=6, no_count=0, present=4) == ["more_votes_than_present:6>4"]
    assert problems(yes_count=7, no_count=0) == ["count_not_in_quote:yes:7"]
    assert problems(yes=["Smith"], yes_count=2, quote="Smith voted yes") == [
        "count_disagrees_with_names:yes:2!=1"
    ]
    assert problems(kind="named", quote="Motion carried") == ["named_vote_without_names"]
    assert problems(quote="Motion carried") == ["tally_without_counts"]


def test_more_votes_than_members_present_or_seats_is_rejected():
    # Four votes cast cannot come from a three-seat body, nor from the three
    # members an attendance line in the same minutes says were present.
    out = check(good(), seats=3)
    assert out.items[0].outcome.vote is None
    assert out.review[0].reason == "more_votes_than_seats:4>3"
    out = check(
        good(
            meeting={
                "attendance": {
                    "present": ["Smith", "Jones", "Lee"],
                    "absent": [],
                    "quote": "Present: Smith, Jones, Lee",
                    "page": 1,
                }
            }
        )
    )
    assert out.items[0].outcome.vote is None
    assert out.review[0].reason == "more_votes_than_present:4>3"


def test_an_unprinted_zero_beside_an_empty_list_is_dropped_not_fatal():
    out = check(
        good(
            vote={
                "no": [],
                "no_count": 0,
                "yes": ["Smith", "Jones", "Lee"],
                "quote": "Yeas: Smith, Jones, Lee.",
            }
        )
    )
    vote = out.items[0].outcome.vote
    assert vote is not None and vote.no_count is None
    assert not out.review


def test_a_date_must_be_printed_in_its_quote():
    out = check(good(meeting={"meeting_date": "2026-03-04"}))
    assert out.meeting_date is None
    assert out.review[0].reason == "date_not_in_quote"


def test_an_unknown_item_key_is_refused_and_an_unanchored_item_dropped():
    out = check(good(item={"item_key": "item:99"}))
    (it,) = out.items
    assert it.item_key is None and it.title is not None  # kept by its printed title
    assert out.review[0].reason == "unknown_item_key"
    out = check(good(item={"item_key": None, "title_quote": "A title nobody printed"}))
    assert out.items == []
    assert {r.reason for r in out.review} == {"quote_not_found", "item_unanchored"}
    assert out.rejected["motion"] == 1 and out.rejected["outcome"] == 1


def test_audit_catches_a_shown_fact_the_text_does_not_back():
    out = check(good())
    record = _record(out)
    assert audit(record, TEXT, seat_count=5) == []
    it = record.items[0]
    it.outcome.grounding.quote = "Motion carried 4-0."
    it.motions[0].mover = "Cole"
    bad = audit(record, TEXT, seat_count=5)
    assert any("outcome: quote is not text" in b for b in bad)
    assert any("Cole not in quote" in b for b in bad)
    assert audit(_record(check(good())), TEXT, seat_count=3) != []


def _record(out):
    from legtrack_platform.docket.extract.schema import MeetingRecord, Usage

    return MeetingRecord(
        body_slug="example-council",
        document_id="d",
        document_sha256="sha",
        meeting_id="m",
        meeting_date=out.meeting_date,
        attendance=out.attendance,
        items=out.items,
        review=out.review,
        method=METHOD,
        pages_read=[1, 2],
        pages_total=2,
        proposed=dict(out.proposed),
        rejected=dict(out.rejected),
        usage=Usage(),
    )


def test_a_long_packet_is_cut_to_the_pages_that_record_decisions():
    filler = "Budget narrative for the parks department and the library. " * 200
    pages = [filler, "Motion by Smith, seconded by Jones. Motion carried.", filler]
    idx = TextIndex("\f".join(pages * 2))
    chunks = plan_chunks(idx)
    read = [u.page for c in chunks for u in c]
    assert read == [2, 5]


# ---------------------------------------------------------------------------
# Flag and keys
# ---------------------------------------------------------------------------


@dataclass
class FakeSettings:
    extract: str = ""
    openrouter_docket_api_key: str = "prod"
    openrouter_api_key: str = "shared"

    def docket_key(self, lane: str) -> str:
        assert lane == "extract"
        return self.extract


def test_nothing_runs_without_the_shadow_flag(monkeypatch):
    monkeypatch.delenv("DOCKET_EXTRACT_SHADOW", raising=False)
    with pytest.raises(ExtractDisabledError):
        ModelConfig.from_env(FakeSettings(extract="x"))


def test_openrouter_takes_only_the_extract_key(monkeypatch):
    monkeypatch.setenv("DOCKET_EXTRACT_SHADOW", "1")
    monkeypatch.delenv("DOCKET_EXTRACT_BASE_URL", raising=False)
    with pytest.raises(ExtractDisabledError, match="not set"):
        ModelConfig.from_env(FakeSettings())
    for borrowed in ("prod", "shared"):
        with pytest.raises(ExtractDisabledError, match="production or shared"):
            ModelConfig.from_env(FakeSettings(extract=borrowed))
    cfg = ModelConfig.from_env(FakeSettings(extract="extract-only"))
    assert cfg.api_key == "extract-only" and cfg.openrouter
    assert cfg.response_format == "json_object"


def test_a_local_server_needs_no_key(monkeypatch):
    monkeypatch.setenv("DOCKET_EXTRACT_SHADOW", "1")
    monkeypatch.setenv("DOCKET_EXTRACT_BASE_URL", "http://127.0.0.1:8080/v1")
    monkeypatch.setenv("DOCKET_EXTRACT_MODEL", "local-smart")
    cfg = ModelConfig.from_env(FakeSettings())
    assert (cfg.api_key, cfg.response_format, cfg.openrouter) == ("local", "json_schema", False)


# ---------------------------------------------------------------------------
# End to end against a fake model
# ---------------------------------------------------------------------------

DOC = StoredDoc(
    id="doc-1", sha256="sha", kind="minutes", url="https://example.test/m.pdf", text=TEXT
)
BODY = BodyContext(
    slug="example-council",
    name="Example City Council",
    kind="city_council",
    seat_count=5,
    roster=("Ann Smith", "Bo Jones", "Cy Lee", "Di Park", "Ed Cole"),
    meeting_id="meeting-1",
    meeting_date="2026-03-03",
    items=(KnownItem(key="item:4", number="4", title="Ordinance 2026-01 rezoning Main Street"),),
)


def fake_model(reply: dict | str, finish: str = "stop"):
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": finish, "message": {"content": content}}],
                "usage": {"prompt_tokens": 1200, "completion_tokens": 300},
            },
        )

    return handler, calls


async def _extract(reply, finish="stop", tmp_path=None):
    handler, calls = fake_model(reply, finish)
    cfg = ModelConfig(
        base_url="http://local.test/v1",
        model="test-model",
        api_key="local",
        response_format="json_schema",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        rec = await GroundedExtractor(ModelClient(cfg, http, tmp_path)).extract(DOC, BODY)
    return rec, calls


async def test_one_document_end_to_end():
    rec, calls = await _extract(good())
    assert rec.method == f"llm:test-model@{PROMPT_SHA}"
    assert len(calls) == 1
    body = calls[0]
    assert body["response_format"]["type"] == "json_schema"
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert "[[page 2]]" in body["messages"][1]["content"]
    assert "item:4 | 4 | Ordinance 2026-01" in body["messages"][1]["content"]
    assert rec.items[0].outcome.status == "passed"
    assert all(f.method == rec.method for f in (rec.items[0], rec.items[0].outcome))
    assert (rec.usage.prompt_tokens, rec.usage.completion_tokens) == (1200, 300)
    assert rec.pages_read == [1, 2] and rec.pages_total == 2
    assert audit(rec, TEXT, seat_count=5) == []


async def test_a_reply_outside_the_schema_shows_nothing():
    raw = good()
    raw["items"][0]["confidence"] = 0.9
    rec, _ = await _extract(raw)
    assert rec.items == [] and rec.meeting_date is None
    assert rec.review[0].reason == "schema_invalid"
    assert rec.errors[0].startswith("schema:")


async def test_a_cut_off_reply_shows_nothing():
    rec, _ = await _extract(json.dumps(good())[:200], finish="length")
    assert rec.items == [] and rec.errors == ["cut_off"]


async def test_a_cached_reply_is_reused(tmp_path):
    _, calls = await _extract(good(), tmp_path=tmp_path)
    rec, again = await _extract(good(), tmp_path=tmp_path)
    assert len(calls) == 1 and again == []
    assert rec.items[0].outcome.status == "passed"


# ---------------------------------------------------------------------------
# The shadow eval
# ---------------------------------------------------------------------------

_TABLES = (
    "local_roll_call_votes, local_outcomes, local_agenda_items, local_meetings,"
    " local_members, local_zip_coverage, local_boundaries, local_bodies,"
    " local_jurisdictions, local_change_log, local_source_documents"
)


@pytest.fixture
async def corpus():
    engine = create_async_engine(TEST_DB_URL, future=True)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as db:
        await db.execute(text(f"truncate {_TABLES} cascade"))
        await db.commit()
        body = next(iter((await ingest.ensure_registry(db)).values()))
        doc = LocalSourceDocument(
            id=uuid.uuid4(),
            url="https://example.test/minutes.pdf",
            kind="minutes",
            retrieved_at=datetime.now(UTC),
            text=TEXT,
            sha256="sha",
        )
        empty = LocalSourceDocument(
            id=uuid.uuid4(),
            url="https://example.test/scan.pdf",
            kind="minutes",
            retrieved_at=datetime.now(UTC),
            text="",
            sha256="sha2",
        )
        db.add_all([doc, empty])
        await db.flush()
        meetings = []
        for i, src in enumerate((doc, empty)):
            m = LocalMeeting(
                body_id=body.id,
                external_key=f"extract-{i}",
                title_as_posted="Regular",
                meeting_date=date(2026, 3, 3 + i),
            )
            db.add(m)
            await db.flush()
            it = LocalAgendaItem(
                meeting_id=m.id,
                item_key="item:4",
                ordinal=4,
                kind="action",
                number="4",
                title_as_posted="Ordinance 2026-01",
            )
            db.add(it)
            await db.flush()
            db.add(
                LocalOutcome(
                    item_id=it.id,
                    status="passed",
                    label="Passed 3-1",
                    source_kind="minutes",
                    source_id=src.id,
                    vote_kind="named",
                    yes=3,
                    no=1,
                )
            )
            for name, pos in (
                ("Smith", "yes"),
                ("Jones", "yes"),
                ("Lee", "yes"),
                ("Park", "no"),
                ("Cole", "absent"),
            ):
                db.add(LocalRollCallVote(item_id=it.id, name=name, position=pos))
            meetings.append(m)
        await db.commit()
    yield body
    async with sm() as db:
        await db.execute(text(f"truncate {_TABLES} cascade"))
        await db.commit()
    await engine.dispose()


async def test_the_corpus_pairs_each_document_with_the_outcomes_read_from_it(corpus):
    cases, skipped = await shadow.load_corpus(TEST_DB_URL, date(2026, 1, 1), date(2026, 6, 1))
    assert skipped == {"no_stored_text": 1, "no_stored_text_outcomes": 1}
    (case,) = cases
    assert case.doc.text == TEXT and case.ctx.slug == corpus.slug
    assert [k.key for k in case.ctx.items] == ["item:4"]
    p = case.parser["item:4"]
    assert (p.status, p.yes, p.no) == ("passed", 3, 1)
    assert sorted(p.roll) == sorted(
        [("Smith", "yes"), ("Jones", "yes"), ("Lee", "yes"), ("Park", "no"), ("Cole", "absent")]
    )


async def test_comparison_counts_outcomes_tallies_and_named_votes(corpus, tmp_path):
    cases, skipped = await shadow.load_corpus(TEST_DB_URL, date(2026, 1, 1), date(2026, 6, 1))
    handler, _ = fake_model(good())
    cfg = ModelConfig(
        base_url="http://local.test/v1",
        model="test-model",
        api_key="local",
        response_format="json_schema",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        m = await shadow.run(cases, GroundedExtractor(ModelClient(cfg, http)), tmp_path, skipped)
    assert m["outcomes"]["agree"] == 1 and m["outcomes"]["agreement_pct"] == 100.0
    assert m["tallies"]["agree"] == 1
    # Cole is absent per the attendance line, so every roll row agrees.
    assert m["named_votes"] == {**m["named_votes"], "rows": 5, "agree": 5, "items_exact": 1}
    assert m["checker"]["shown_facts_failing_audit"] == 0
    assert m["checker"]["facts_rejected"] == 0
    assert (tmp_path / "records.jsonl").exists() and (tmp_path / "compare.jsonl").exists()
