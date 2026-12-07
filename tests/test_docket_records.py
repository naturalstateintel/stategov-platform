"""Records-request desk (Square statewide WS9): templates, hash lock, batch
sheet, records-fed freshness, and the desk's database flow. Nothing here sends
or drafts email; there is no code that could."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select, text

from legtrack_platform.api import docket_health
from legtrack_platform.docket import ledger
from legtrack_platform.docket.models import LocalBody, LocalJurisdiction
from legtrack_platform.docket.parsing import CHICAGO
from legtrack_platform.docket.records import desk, lock, sheet, templates
from legtrack_platform.docket.records.config import DEFAULT_REQUESTER, RecordsSettings
from legtrack_platform.docket.records.freshness import (
    RequestFacts,
    add_business_days,
    records_feed,
    response_due_on,
)
from legtrack_platform.docket.records.models import (
    RecordsBodyCustodian,
    RecordsCustodian,
    RecordsReceivedDocument,
    RecordsRequestEvent,
)

FULL = RecordsSettings(
    requester=DEFAULT_REQUESTER,
    signer_name="Records Reviewer",
    signer_phone="(479) 555-0100",
    reply_to="records@example.org",
)
EMPTY_SIGNATURE = RecordsSettings(requester=DEFAULT_REQUESTER, signer_name="Records Reviewer")


# ---- templates --------------------------------------------------------------


def test_all_seven_templates_load_with_notes():
    loaded = templates.load_templates()
    assert sorted(loaded) == ["T1", "T2", "T3", "T4", "T5", "T6", "T7"]
    for tpl in loaded.values():
        assert tpl.notes, f"{tpl.code} has no usage note"
        assert tpl.subject and tpl.body


@pytest.mark.parametrize("code", ["T1", "T2", "T3", "T4", "T5", "T6", "T7"])
def test_templates_pass_the_voice_and_policy_lint(code):
    assert templates.lint(templates.get_template(code)) == []


def test_lint_catches_dashes_fees_threats_deadlines_and_wraps():
    bad = templates.Template(
        code="T1",
        notes=("x",),
        subject="Minutes — please",
        body=(
            "If there's a cost, please let me know first. We may file a lawsuit within 3 business days, "
            "and this line is long enough to count as a paragraph\ncontinued on a new line."
        ),
    )
    problems = " | ".join(templates.lint(bad))
    for expect in ("dash", "fee language", "legal pressure", "deadline", "hard-wrapped"):
        assert expect in problems


def test_quorum_court_is_not_legal_pressure():
    tpl = templates.Template(code="T6", notes=("x",), subject="s", body="The quorum court meets.")
    assert templates.lint(tpl) == []


def test_no_template_mentions_paying():
    for tpl in templates.load_templates().values():
        assert "cost" not in (tpl.subject + tpl.body).lower()
        assert "$" not in tpl.body


def test_render_fills_every_field_and_keeps_requester_from_config():
    values = {
        "greeting": "Hi Ms. Example,",
        "body_name": "Example County Quorum Court",
        "record_name": "Journal of Proceedings",
        "coverage_from_text": "January 1, 2025",
        "coverage_through_text": "September 10, 2026",
        "requester": DEFAULT_REQUESTER,
        "signer_name": "Records Reviewer",
        "signer_phone": "(479) 555-0100",
        "reply_to": "records@example.org",
    }
    out = templates.render("T1", values)
    assert out.ready
    assert "{" not in out.subject + out.body
    assert "as Records Requester, StateGov Self-Hosted," in out.body
    assert out.subject == "Example County Quorum Court Journal of Proceedings for The Square"


def test_render_reports_missing_and_never_guesses():
    out = templates.render("T1", {"body_name": "X Board", "signer_phone": "  ", "reply_to": None})
    assert not out.ready
    assert "reply_to" in out.missing
    assert "{reply_to}" in out.body


def test_empty_signer_phone_drops_its_signature_line():
    values = {
        "greeting": "Hello,",
        "body_name": "X Board",
        "record_name": "minutes",
        "coverage_from_text": "January 1, 2025",
        "coverage_through_text": "September 30, 2026",
        "requester": DEFAULT_REQUESTER,
        "signer_name": "Records Reviewer",
        "signer_phone": "",
        "reply_to": "records@example.org",
    }
    out = templates.render("T1", values)
    assert out.ready
    assert "signer_phone" not in out.missing
    assert out.body.endswith("Thank you,\nRecords Reviewer\nrecords@example.org")
    with_phone = templates.render("T1", {**values, "signer_phone": "(479) 555-0100"})
    assert with_phone.body.endswith("Records Reviewer\n(479) 555-0100\nrecords@example.org")
    # T4 says "happy to call ... {signer_phone}" mid-sentence: still required.
    t4 = templates.render("T4", {"signer_phone": ""})
    assert "signer_phone" in t4.missing


def test_date_helpers():
    assert templates.date_text(date(2026, 10, 1)) == "October 1, 2026"
    assert templates.date_text(None) is None
    assert (
        templates.dates_text([date(2026, 10, 15), date(2026, 10, 1)])
        == "October 1 and October 15, 2026"
    )
    assert (
        templates.dates_text([date(2025, 12, 11), date(2026, 1, 8)])
        == "December 11, 2025 and January 8, 2026"
    )
    assert templates.dates_text([]) is None
    assert templates.greeting(None) == "Hello,"
    assert templates.greeting("Ms. Example") == "Hi Ms. Example,"


def test_template_parser_rejects_malformed_files():
    with pytest.raises(templates.TemplateError):
        templates.parse_template("T9", "# note\nno subject\n\nbody")
    with pytest.raises(templates.TemplateError):
        templates.parse_template("T9", "Subject: x\nbody right away")
    with pytest.raises(templates.TemplateError):
        templates.get_template("T9")


# ---- hash lock ----------------------------------------------------------------


def test_text_hash_covers_recipient_subject_and_body():
    base = lock.text_sha256("a@example.org", "Subject", "Body")
    assert base == lock.text_sha256("a@example.org", "Subject", "Body")
    assert base != lock.text_sha256("b@example.org", "Subject", "Body")
    assert base != lock.text_sha256("a@example.org", "Subject.", "Body")
    assert base != lock.text_sha256("a@example.org", "Subject", "Body ")


def test_batch_hash_ignores_order_but_not_membership():
    a, b, c = ("1", "aa"), ("2", "bb"), ("3", "cc")
    assert lock.batch_sha256([a, b]) == lock.batch_sha256([b, a])
    assert lock.batch_sha256([a, b]) != lock.batch_sha256([a, b, c])
    assert lock.batch_sha256([a, b]) != lock.batch_sha256([a, ("2", "bx")])


def _msg(rid: str, body: str, stored: str | None = None) -> lock.LockedMessage:
    sha = lock.text_sha256("c@example.org", "S", body)
    return lock.LockedMessage(
        rid, "c@example.org", "S", body, stored if stored is not None else sha
    )


def test_check_batch_refuses_any_change():
    m1, m2 = _msg("1", "one"), _msg("2", "two")
    approved = lock.batch_sha256((m.request_id, m.current_sha256) for m in (m1, m2))
    lock.check_batch(approved, [m1, m2], "1")
    with pytest.raises(lock.HashLockError):
        lock.check_batch(None, [m1, m2], "1")
    with pytest.raises(lock.HashLockError):
        lock.check_batch(approved, [m1, m2], "3")
    edited = lock.LockedMessage("2", "c@example.org", "S", "two, edited", m2.stored_sha256)
    with pytest.raises(lock.HashLockError, match="changed after review"):
        lock.check_batch(approved, [m1, edited], "1")
    rehashed = _msg("2", "two, edited")
    with pytest.raises(lock.HashLockError, match="changed after approval"):
        lock.check_batch(approved, [m1, rehashed], "1")


# ---- batch sheet ---------------------------------------------------------------


def test_sample_sheet_renders_every_template_and_flags_missing_signature():
    page = sheet.render_sheet(sheet.sample_batch(EMPTY_SIGNATURE))
    assert page.startswith("<!doctype html>")
    for code in ("T1", "T2", "T3", "T4", "T5", "T6", "T7"):
        assert f"{code}: " in page
    assert "Not ready" in page and "missing signer_phone" in page
    assert "not confirmed" in page
    assert "Nothing on this page has been sent." in page
    assert "<script" not in page and "http" not in page.split("<body>")[1]


def test_sheet_is_deterministic_and_shows_the_batch_hash():
    batch = sheet.sample_batch(FULL)
    page = sheet.render_sheet(batch)
    assert page == sheet.render_sheet(sheet.sample_batch(FULL))
    assert batch.content_sha256 in page
    assert lock.short(batch.content_sha256) in page
    assert "Waiting for approval" in page


def test_sheet_escapes_html_and_marks_changed_text():
    item = sheet.SheetItem(
        request_id="r1",
        body_name="<b>Board</b>",
        place_name=None,
        office_title="Clerk & Recorder",
        template="T2",
        tier="A",
        coverage_from=None,
        coverage_through=date(2026, 10, 1),
        meeting_dates=(date(2026, 10, 1),),
        records_described=None,
        to_address="c@example.org",
        subject="S",
        body_text="<script>alert(1)</script>",
        text_sha256="0" * 64,
    )
    batch = sheet.SheetBatch(
        batch_id="b",
        label=None,
        state="approved",
        created_at=None,
        approved_sha256="f" * 64,
        approved_by="tal",
        approved_at=None,
        requester=DEFAULT_REQUESTER,
        requester_confirmed=True,
        items=(item,),
    )
    page = sheet.render_sheet(batch)
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert "&lt;b&gt;Board&lt;/b&gt;" in page and "Clerk &amp; Recorder" in page
    assert "text changed since it was hashed" in page
    assert "Changed after approval" in page


def test_sheet_cli_writes_sample(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKET_RECORDS_SIGNER_PHONE", "")
    out = tmp_path / "s.html"
    assert sheet.main(["--sample", "--out", str(out)]) == 0
    assert "Records requests" in out.read_text()


# ---- records feed for the ledger (critic finding 12) --------------------------
#
# The stale rule is docket.ledger's. These tests check the feed the desk builds
# and that the ledger, fed it, judges by coverage and due date, not arrival.


def _at(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, 9, 0, tzinfo=CHICAGO)


def _judge(reqs: list[RequestFacts], tier: str | None, today: date) -> str | None:
    return ledger.records_state(records_feed(reqs, tier), today)[0]


def test_business_days_and_statutory_due_date():
    fri = date(2026, 10, 23)
    assert add_business_days(fri, 0) == fri
    assert add_business_days(fri, 1) == date(2026, 10, 26)  # Monday
    assert response_due_on(fri) == date(2026, 10, 28)  # Wednesday
    assert response_due_on(fri, holidays=[date(2026, 10, 26)]) == date(2026, 10, 29)
    with pytest.raises(ValueError):
        add_business_days(fri, -1)


def _pope_answered() -> RequestFacts:
    # Journals through Sept 10 arrived Oct 19 (the Pope pattern).
    return RequestFacts(
        state="fulfilled",
        coverage_through=date(2026, 9, 10),
        sent_at=_at(2026, 10, 19),
        response_due_on=date(2026, 10, 22),
        responded_at=_at(2026, 10, 19) + timedelta(hours=3),
    )


def test_desk_row_with_nothing_sent_has_no_coverage():
    feed = records_feed([], "A")
    assert feed == ledger.RecordsFeed(cadence_days=30, covering_through=None)
    assert _judge([], "A", date(2026, 10, 26)) == "stale"


def test_answered_request_feeds_coverage_and_closes_the_ask():
    feed = records_feed([_pope_answered()], "A")
    assert feed.covering_through == date(2026, 9, 10)
    assert feed.last_request_sent_at == _at(2026, 10, 19)
    assert feed.response_due_on == date(2026, 10, 22)
    assert feed.last_response_at > feed.last_request_sent_at
    # Tier A: 30 + 30 days past what the journals cover.
    assert _judge([_pope_answered()], "A", date(2026, 11, 9)) == "fresh"
    assert _judge([_pope_answered()], "A", date(2026, 11, 10)) == "stale"


def test_open_request_is_fresh_until_due_then_stale():
    reqs = [
        _pope_answered(),
        RequestFacts(state="sent", coverage_through=date(2026, 11, 5), sent_at=_at(2026, 11, 9)),
    ]
    feed = records_feed(reqs, "A")
    assert feed.response_due_on == date(2026, 11, 12)  # computed: 3 working days
    assert feed.last_response_at == _pope_answered().responded_at  # before the send: open
    assert feed.covering_through == date(2026, 9, 10)
    assert _judge(reqs, "A", date(2026, 11, 12)) == "fresh"
    assert _judge(reqs, "A", date(2026, 11, 13)) == "stale"


def test_answer_to_an_older_ask_does_not_close_the_newer_one():
    older = RequestFacts(
        state="fulfilled",
        coverage_through=date(2026, 10, 1),
        sent_at=_at(2026, 10, 5),
        responded_at=_at(2026, 11, 10),
    )
    newer = RequestFacts(state="acknowledged", sent_at=_at(2026, 11, 9))
    feed = records_feed([older, newer], "A")
    assert feed.last_request_sent_at == _at(2026, 11, 9)
    assert feed.last_response_at is None
    assert feed.covering_through == date(2026, 10, 1)


def test_quarterly_body_is_not_stale_after_90_days_without_documents():
    # The crawl rule would call this stale at 90 days. The records feed does not.
    reqs = [
        RequestFacts(
            state="fulfilled",
            coverage_through=date(2026, 6, 30),
            sent_at=_at(2026, 7, 6),
            responded_at=_at(2026, 7, 8),
        )
    ]
    assert _judge(reqs, "B", date(2026, 6, 30) + timedelta(days=121)) == "fresh"
    assert _judge(reqs, "B", date(2026, 6, 30) + timedelta(days=122)) == "stale"


def test_partial_and_not_yet_approved_do_not_move_coverage():
    reqs = [
        _pope_answered(),
        RequestFacts(
            state="partial",
            coverage_through=date(2026, 10, 1),
            sent_at=_at(2026, 11, 9),
            responded_at=_at(2026, 11, 10),
        ),
        RequestFacts(
            state="not_yet_approved",
            coverage_through=date(2026, 11, 5),
            sent_at=_at(2026, 11, 20),
            responded_at=_at(2026, 11, 20) + timedelta(hours=1),
        ),
    ]
    feed = records_feed(reqs, "A")
    assert feed.covering_through == date(2026, 9, 10)
    assert feed.last_response_at > feed.last_request_sent_at


def test_no_records_answer_counts_as_covered():
    reqs = [
        RequestFacts(
            state="no_records",
            coverage_through=date(2026, 10, 1),
            sent_at=_at(2026, 10, 5),
            responded_at=_at(2026, 10, 6),
        )
    ]
    assert records_feed(reqs, "A").covering_through == date(2026, 10, 1)


def test_request_closed_without_an_answer_is_not_open():
    reqs = [RequestFacts(state="withdrawn", sent_at=_at(2026, 10, 5))]
    feed = records_feed(reqs, "A")
    assert feed.last_response_at == feed.last_request_sent_at
    assert _judge(reqs, None, date(2026, 12, 1)) == "fresh"  # on demand, nothing out


def test_stored_due_date_wins_over_the_computed_one():
    reqs = [
        RequestFacts(state="sent", sent_at=_at(2026, 11, 9), response_due_on=date(2026, 11, 13))
    ]
    assert records_feed(reqs, "A").response_due_on == date(2026, 11, 13)


def test_tiers_map_to_the_ledger_cadence():
    assert records_feed([], "A").cadence_days == 30
    assert records_feed([], "B").cadence_days == 91
    assert records_feed([], "C").cadence_days is None
    assert records_feed([], None).cadence_days is None
    with pytest.raises(ValueError):
        records_feed([], "Z")
    overdue = [RequestFacts(state="sent", sent_at=_at(2026, 10, 5))]
    assert _judge(overdue, "C", date(2026, 10, 26)) == "stale"


# Follow-ups and thank-yous (T3, T4, T5) belong to the ask they answer. They
# never open, move or close a due date of their own (WS9 review finding 1).


def _ask(state: str, sent: datetime, **kw) -> RequestFacts:
    return RequestFacts(state=state, template="T1", id=uuid.uuid4(), sent_at=sent, **kw)


def _reply(template: str, parent: RequestFacts, state: str, sent: datetime, **kw) -> RequestFacts:
    return RequestFacts(
        state=state,
        template=template,
        id=uuid.uuid4(),
        parent_request_id=parent.id,
        sent_at=sent,
        **kw,
    )


def test_thank_you_after_an_answer_is_not_an_open_request():
    # T1 fulfilled Oct 5, then a T5 thank-you sent Oct 6 (state 'sent').
    t1 = _ask(
        "fulfilled",
        _at(2026, 10, 1),
        coverage_through=date(2026, 9, 30),
        responded_at=_at(2026, 10, 5),
    )
    t5 = _reply("T5", t1, "sent", _at(2026, 10, 6))
    feed = records_feed([t1, t5], "C")
    assert feed.last_request_sent_at == _at(2026, 10, 1)
    assert feed.last_response_at == _at(2026, 10, 5)
    for today in (date(2026, 10, 9), date(2026, 10, 13), date(2027, 3, 1)):
        assert _judge([t1, t5], "C", today) == "fresh"
    # Tier A: judged on what the answer covers, never as an overdue thank-you.
    assert _judge([t1, t5], "A", date(2026, 10, 13)) == "fresh"
    state, why = ledger.records_state(records_feed([t1, t5], "A"), date(2026, 12, 1))
    assert state == "stale" and "no request is waiting" in why


def test_nudge_does_not_reset_the_clock_of_an_unanswered_ask():
    # T1 sent Oct 1 (due Oct 6), no reply; T3 nudge Oct 8. Still overdue Oct 9.
    t1 = _ask("sent", _at(2026, 10, 1), response_due_on=date(2026, 10, 6))
    t3 = _reply("T3", t1, "sent", _at(2026, 10, 8))
    feed = records_feed([t1, t3], "C")
    assert feed.last_request_sent_at == _at(2026, 10, 1)
    assert feed.response_due_on == date(2026, 10, 6)
    assert feed.last_response_at is None
    state, why = ledger.records_state(feed, date(2026, 10, 9))
    assert state == "stale" and "2026-10-06" in why
    # A second follow-up does not hide it either.
    t4 = _reply("T4", t3, "sent", _at(2026, 10, 15))
    assert _judge([t1, t3, t4], "C", date(2026, 10, 16)) == "stale"
    # Without a stored due date the clock still runs from the ask, not the nudge.
    bare = _ask("sent", _at(2026, 10, 1))
    nudge = _reply("T3", bare, "sent", _at(2026, 10, 8))
    assert records_feed([bare, nudge], "C").response_due_on == date(2026, 10, 6)


def test_answer_after_a_nudge_closes_the_ask_for_good():
    # The clerk answers in the thread after the nudge: T1 fulfilled Oct 9,
    # the T3 itself is still 'sent'.
    t1 = _ask(
        "fulfilled",
        _at(2026, 10, 1),
        coverage_through=date(2026, 9, 30),
        responded_at=_at(2026, 10, 9),
    )
    t3 = _reply("T3", t1, "sent", _at(2026, 10, 8))
    feed = records_feed([t1, t3], "C")
    assert feed.last_response_at == _at(2026, 10, 9)
    for today in (date(2026, 10, 13), date(2026, 10, 14), date(2027, 1, 4)):
        assert _judge([t1, t3], "C", today) == "fresh"
    assert _judge([t1, t3], "A", date(2026, 10, 14)) == "fresh"
    assert records_feed([t1, t3], "A").covering_through == date(2026, 9, 30)


def test_answer_recorded_on_the_reply_closes_its_ask():
    # The watcher may file the clerk's in-thread answer on the nudge instead.
    t1 = _ask("sent", _at(2026, 10, 1), coverage_through=date(2026, 9, 30))
    t3 = _reply("T3", t1, "fulfilled", _at(2026, 10, 8), responded_at=_at(2026, 10, 9))
    feed = records_feed([t1, t3], "A")
    assert feed.last_request_sent_at == _at(2026, 10, 1)
    assert feed.last_response_at == _at(2026, 10, 9)
    assert feed.covering_through == date(2026, 9, 30)  # the ask's coverage
    assert _judge([t1, t3], "C", date(2026, 10, 14)) == "fresh"
    # A reply answered with "not approved yet" closes the ask but covers nothing.
    t4 = _reply("T4", t1, "not_yet_approved", _at(2026, 10, 8), responded_at=_at(2026, 10, 9))
    feed = records_feed([t1, t4], "A")
    assert feed.last_response_at == _at(2026, 10, 9) and feed.covering_through is None
    # Withdrawing a nudge is our bookkeeping, not an answer: the ask stays open.
    gone = _reply("T3", t1, "withdrawn", _at(2026, 10, 8))
    assert records_feed([t1, gone], "C").last_response_at is None


def test_replies_without_their_ask_are_ignored():
    orphan = RequestFacts(state="sent", template="T5", id=uuid.uuid4(), sent_at=_at(2026, 10, 6))
    lost = _reply("T3", _ask("sent", _at(2026, 9, 1)), "sent", _at(2026, 10, 8))
    feed = records_feed([orphan, lost], "C")
    assert feed.last_request_sent_at is None
    assert _judge([orphan, lost], "C", date(2026, 12, 1)) == "fresh"
    # A loop of replies never resolves to an ask and never hangs.
    a_id, b_id = uuid.uuid4(), uuid.uuid4()
    loop = [
        RequestFacts(state="sent", template="T3", id=a_id, parent_request_id=b_id),
        RequestFacts(state="sent", template="T4", id=b_id, parent_request_id=a_id),
    ]
    assert records_feed(loop, "A").last_request_sent_at is None


def test_newer_ask_after_a_thanked_answer_runs_its_own_clock():
    t1 = _ask(
        "fulfilled",
        _at(2026, 10, 1),
        coverage_through=date(2026, 9, 30),
        responded_at=_at(2026, 10, 5),
    )
    t5 = _reply("T5", t1, "sent", _at(2026, 10, 6))
    t2 = RequestFacts(state="sent", template="T2", id=uuid.uuid4(), sent_at=_at(2026, 11, 2))
    feed = records_feed([t1, t5, t2], "C")
    assert feed.last_request_sent_at == _at(2026, 11, 2)
    assert feed.response_due_on == date(2026, 11, 5)
    assert feed.last_response_at == _at(2026, 10, 5)
    assert _judge([t1, t5, t2], "C", date(2026, 11, 5)) == "fresh"
    assert _judge([t1, t5, t2], "C", date(2026, 11, 6)) == "stale"


# ---- database flow ------------------------------------------------------------


async def _seed(db, *, email: str | None = "clerk@example.org", do_not_contact: bool = False):
    tag = uuid.uuid4().hex[:8]
    jur = LocalJurisdiction(
        id=uuid.uuid4(), slug=f"ws9-county-{tag}", level="county", name=f"Example County {tag}"
    )
    db.add(jur)
    await db.flush()
    body = LocalBody(
        id=uuid.uuid4(),
        slug=f"ws9-qc-{tag}",
        jurisdiction_id=jur.id,
        level="county",
        kind="quorum_court",
        name=f"Example County {tag} Quorum Court",
        short_name="Quorum Court",
        coverage={},
        typical_lags={},
        participation=[],
    )
    cust = RecordsCustodian(
        id=uuid.uuid4(),
        office_title=f"Example County {tag} Clerk",
        person_name="Internal Name",
        salutation="Ms. Example",
        email=email,
        do_not_contact=do_not_contact,
    )
    db.add_all([body, cust])
    await db.flush()
    db.add(
        RecordsBodyCustodian(
            body_id=body.id,
            custodian_id=cust.id,
            record_kinds=["minutes"],
            tier="A",
            record_name="Journal of Proceedings",
        )
    )
    await db.flush()
    return body, cust


async def _events(db, request_id) -> list[str]:
    rows = await db.execute(
        select(RecordsRequestEvent.kind)
        .where(RecordsRequestEvent.request_id == request_id)
        .order_by(RecordsRequestEvent.seq)
    )
    return list(rows.scalars())


@pytest.mark.asyncio
async def test_records_schema_exists_and_is_separate(db):
    rows = await db.execute(
        text(
            "select table_name from information_schema.tables where table_schema = 'docket_records'"
            " order by 1"
        )
    )
    assert list(rows.scalars()) == [
        "batches",
        "body_custodians",
        "custodians",
        "received_documents",
        "request_events",
        "requests",
    ]
    # The golden export copies public.local_*; none of the desk's tables match.
    rows = await db.execute(
        text(
            "select count(*) from information_schema.tables where table_schema = 'public'"
            " and table_name like 'local\\_records%'"
        )
    )
    assert rows.scalar_one() == 0


@pytest.mark.asyncio
async def test_draft_batch_approve_and_lock(db):
    body, cust = await _seed(db)
    t1 = await desk.draft_request(
        db,
        body_id=body.id,
        custodian_id=cust.id,
        template="T1",
        coverage_from=date(2025, 1, 1),
        coverage_through=date(2026, 9, 10),
        records_described="Backlog since January 2025",
        settings=FULL,
    )
    assert t1.missing_fields == [] and t1.tier == "A"
    assert t1.to_address == "clerk@example.org"
    assert t1.subject.endswith("Journal of Proceedings for The Square")
    assert t1.body_text.startswith("Hi Ms. Example,")
    assert "Internal Name" not in t1.body_text
    assert t1.requester == DEFAULT_REQUESTER

    batch = await desk.build_batch(db, label="test")
    assert batch is not None and batch.state == "open"
    members = [t1]
    with pytest.raises(lock.HashLockError):
        await desk.approve_batch(db, batch.id, approver="tal", confirm_sha256="0" * 64)
    with pytest.raises(lock.HashLockError):
        await desk.assert_sendable(db, t1.id)

    await desk.approve_batch(
        db, batch.id, approver="tal", confirm_sha256=lock.short(batch.content_sha256)
    )
    assert batch.state == "approved" and batch.approved_sha256 == batch.content_sha256
    assert all(m.state == "approved" for m in members)
    assert (await desk.assert_sendable(db, t1.id)).id == t1.id

    # An edit after approval voids it, and the old hash no longer approves.
    old = batch.approved_sha256
    await desk.edit_request(db, t1.id, actor="tal", body_text=t1.body_text + "\n\nOne more line.")
    assert batch.state == "open" and batch.approved_sha256 is None
    assert t1.state == "in_batch"
    with pytest.raises(lock.HashLockError):
        await desk.assert_sendable(db, t1.id)
    with pytest.raises(lock.HashLockError):
        await desk.approve_batch(db, batch.id, approver="tal", confirm_sha256=old)
    await desk.approve_batch(db, batch.id, approver="tal", confirm_sha256=batch.content_sha256)
    await desk.assert_sendable(db, t1.id)

    assert await _events(db, t1.id) == [
        "drafted",
        "batched",
        "approved",
        "edited",
        "approval_voided",
        "approved",
    ]
    await db.rollback()


@pytest.mark.asyncio
async def test_missing_signature_blocks_approval(db):
    body, cust = await _seed(db)
    req = await desk.draft_request(
        db,
        body_id=body.id,
        custodian_id=cust.id,
        template="T2",
        meeting_dates=[date(2026, 10, 1)],
        settings=EMPTY_SIGNATURE,
    )
    assert req.missing_fields == []  # T2 signs with the name only
    t6 = await desk.draft_request(
        db, body_id=body.id, custodian_id=cust.id, template="T6", settings=EMPTY_SIGNATURE
    )
    assert set(t6.missing_fields) == {"reply_to"}  # an empty phone line is left out
    batch = await desk.build_batch(db)
    with pytest.raises(desk.DeskError, match="not ready"):
        await desk.approve_batch(db, batch.id, approver="tal", confirm_sha256=batch.content_sha256)
    page = sheet.render_sheet(await sheet.load_batch(db, batch.id, EMPTY_SIGNATURE))
    assert "missing reply_to" in page and "Not ready" in page
    assert req.coverage_through == date(2026, 10, 1)
    await db.rollback()


@pytest.mark.asyncio
async def test_no_address_and_do_not_contact(db):
    body, cust = await _seed(db, email=None)
    req = await desk.draft_request(
        db, body_id=body.id, custodian_id=cust.id, template="T1", settings=FULL
    )
    assert "to_address" in req.missing_fields
    body2, cust2 = await _seed(db, do_not_contact=True)
    with pytest.raises(desk.DeskError, match="do not contact"):
        await desk.draft_request(
            db, body_id=body2.id, custodian_id=cust2.id, template="T1", settings=FULL
        )
    await db.rollback()


@pytest.mark.asyncio
async def test_follow_up_replies_in_thread_and_send_is_recorded(db):
    body, cust = await _seed(db)
    first = await desk.draft_request(
        db,
        body_id=body.id,
        custodian_id=cust.id,
        template="T2",
        meeting_dates=[date(2026, 10, 1)],
        settings=FULL,
    )
    batch = await desk.build_batch(db)
    await desk.approve_batch(db, batch.id, approver="tal", confirm_sha256=batch.content_sha256)
    sent_at = datetime(2026, 11, 9, 8, 30, tzinfo=CHICAGO)
    await desk.mark_sent(
        db,
        first.id,
        sent_at=sent_at,
        sending_mailbox="records@example.org",
        gmail_message_id="m1",
        gmail_thread_id="t1",
        sent_text_sha256="f" * 64,
    )
    assert first.state == "sent"
    assert first.response_due_on == date(2026, 11, 12)
    assert first.next_follow_up_on == date(2026, 11, 16)
    assert (await _events(db, first.id))[-2:] == ["sent", "sent_text_differs"]
    with pytest.raises(desk.DeskError):
        await desk.edit_request(db, first.id, actor="tal", body_text="x")

    with pytest.raises(desk.DeskError, match="parent_request_id"):
        await desk.draft_request(
            db, body_id=body.id, custodian_id=cust.id, template="T3", settings=FULL
        )
    nudge = await desk.draft_request(
        db,
        body_id=body.id,
        custodian_id=cust.id,
        template="T4",
        parent_request_id=first.id,
        settings=FULL,
    )
    assert nudge.subject == "Re: " + first.subject
    assert "my request of November 9, 2026" in nudge.body_text
    assert "October 1, 2026 meeting" in nudge.body_text
    assert nudge.missing_fields == []

    feeds = await desk.records_feeds(db, [body.id])
    feed = feeds[body.id]
    assert feed.cadence_days == 30 and feed.covering_through is None
    assert feed.last_request_sent_at == sent_at and feed.response_due_on == date(2026, 11, 12)
    assert ledger.records_state(feed, date(2026, 11, 12))[0] == "fresh"
    assert ledger.records_state(feed, date(2026, 11, 13))[0] == "stale"
    # The health endpoint reads the same feeds.
    assert (await docket_health.records_feeds(db))[body.id] == feed
    await db.rollback()


async def _approved(db, body, cust, template="T2", **kw):
    req = await desk.draft_request(
        db,
        body_id=body.id,
        custodian_id=cust.id,
        template=template,
        meeting_dates=[date(2026, 10, 1)],
        settings=FULL,
        **kw,
    )
    batch = await desk.build_batch(db)
    await desk.approve_batch(db, batch.id, approver="tal", confirm_sha256=batch.content_sha256)
    return req


@pytest.mark.asyncio
async def test_do_not_contact_after_batching_blocks_approval_and_send(db):
    body, cust = await _seed(db)
    req = await desk.draft_request(
        db,
        body_id=body.id,
        custodian_id=cust.id,
        template="T2",
        meeting_dates=[date(2026, 10, 1)],
        settings=FULL,
    )
    batch = await desk.build_batch(db)
    cust.do_not_contact = True  # the clerk asked us to stop after the draft
    await db.flush()
    with pytest.raises(desk.DeskError, match="1 marked do not contact"):
        await desk.approve_batch(db, batch.id, approver="tal", confirm_sha256=batch.content_sha256)
    assert batch.state == "open" and req.state == "in_batch"

    # Approved first, marked after: the send check refuses it.
    cust.do_not_contact = False
    await db.flush()
    await desk.approve_batch(db, batch.id, approver="tal", confirm_sha256=batch.content_sha256)
    assert (await desk.assert_sendable(db, req.id)).id == req.id
    cust.do_not_contact = True
    await db.flush()
    with pytest.raises(desk.DeskError, match="do not contact"):
        await desk.assert_sendable(db, req.id)
    await db.rollback()


@pytest.mark.asyncio
async def test_recording_template_is_off_unless_enabled(db):
    body, cust = await _seed(db)
    assert "T7" not in RecordsSettings().enabled
    assert RecordsSettings().enabled == {"T1", "T2", "T3", "T4", "T5", "T6"}
    with pytest.raises(desk.DeskError, match="T7 is not enabled"):
        await desk.draft_request(
            db, body_id=body.id, custodian_id=cust.id, template="T7", settings=FULL
        )
    on = FULL.model_copy(update={"enabled_templates": "T1, T2, t7"})
    assert on.enabled == {"T1", "T2", "T7"}
    req = await desk.draft_request(
        db, body_id=body.id, custodian_id=cust.id, template="T7", settings=on
    )
    assert req.template == "T7"
    with pytest.raises(desk.DeskError, match="T6 is not enabled"):
        await desk.draft_request(
            db, body_id=body.id, custodian_id=cust.id, template="T6", settings=on
        )
    await db.rollback()


@pytest.mark.asyncio
async def test_sent_thank_you_and_nudge_keep_the_ask_clock(db):
    body, cust = await _seed(db)
    first = await _approved(db, body, cust)
    await desk.mark_sent(
        db,
        first.id,
        sent_at=datetime(2026, 10, 1, 9, 0, tzinfo=CHICAGO),
        sending_mailbox="records@example.org",
    )
    assert first.response_due_on == date(2026, 10, 6)
    nudge = await _approved(db, body, cust, template="T3", parent_request_id=first.id)
    await desk.mark_sent(
        db,
        nudge.id,
        sent_at=datetime(2026, 10, 8, 9, 0, tzinfo=CHICAGO),
        sending_mailbox="records@example.org",
    )
    # A nudge starts no statutory clock, but the next follow-up step is dated.
    assert nudge.response_due_on is None
    assert nudge.next_follow_up_on == date(2026, 10, 15)
    feed = (await desk.records_feeds(db, [body.id]))[body.id]
    assert feed.last_request_sent_at == first.sent_at
    assert feed.response_due_on == date(2026, 10, 6)
    assert ledger.records_state(feed, date(2026, 10, 9))[0] == "stale"

    # The clerk answers in the thread; we thank them.
    first.state = "fulfilled"
    first.responded_at = datetime(2026, 10, 9, 14, 0, tzinfo=CHICAGO)
    await db.flush()
    thanks = await _approved(db, body, cust, template="T5", parent_request_id=first.id)
    await desk.mark_sent(
        db,
        thanks.id,
        sent_at=datetime(2026, 10, 12, 9, 0, tzinfo=CHICAGO),
        sending_mailbox="records@example.org",
    )
    assert thanks.response_due_on is None and thanks.next_follow_up_on is None
    feed = (await desk.records_feeds(db, [body.id]))[body.id]
    assert feed.covering_through == date(2026, 10, 1)
    assert feed.last_request_sent_at == first.sent_at
    assert feed.last_response_at == first.responded_at
    assert ledger.records_state(feed, date(2026, 10, 14))[0] == "fresh"
    assert (await docket_health.records_feeds(db))[body.id] == feed
    await db.rollback()


@pytest.mark.asyncio
async def test_received_document_cannot_publish_before_privacy_clearance(db):
    _body, cust = await _seed(db)
    doc = RecordsReceivedDocument(
        id=uuid.uuid4(),
        custodian_id=cust.id,
        sha256="a" * 64,
        doc_class="other",
        published_at=datetime(2026, 10, 26, tzinfo=CHICAGO),
    )
    db.add(doc)
    with pytest.raises(Exception, match="ck_received_published_cleared"):
        await db.flush()
    await db.rollback()
