"""Watch terms match on word boundaries, not raw substrings.

Regression cover for two false positives seen in one rendered production
digest, plus the escaping that makes a public-form term safe to use as a
regex:

  - `ems` (a real saved term, "provider workforce & ems") fired inside
    "items", "problems", "systems" and "themselves" in an Alzheimer's council
    document;
  - `mac` (a real saved term, Maximum Allowable Cost) fired on the meeting
    ROOM, because ArkLeg's agenda header repeats the location verbatim
    ("Room A, MAC") and 98 of the 106 agendas on file carry it. Word
    boundaries alone do not fix that one — MAC is a whole word there — so the
    room string is cut from the agenda match text as well.

Also pinned here, because they are what a word-boundary rule is most likely
to break on the way past:

  - multi-word phrases still match, including in the plural;
  - a term full of regex metacharacters matches literally and never errors;
  - exclusions still beat a positive match.

EVERYTHING RUNS INSIDE THE `db` FIXTURE'S TRANSACTION AND NOTHING COMMITS.
That is deliberate and is not the seed-over-asyncpg pattern the neighbouring
worker tests use. These tests assert that an event was NOT emitted, and the
Postgres on :5433 is shared — a second checkout running its own suite against
it will happily run ITS copy of the emitters over subscriptions this module
committed, and insert exactly the substring matches being asserted against.
Uncommitted rows are invisible to that, so the subscriptions here cannot be
matched by anyone else's code, and the rollback leaves the shared DB clean.
"""

import datetime
import json
import uuid

import pytest
from sqlalchemy import text

from legtrack_platform.workers.alert_events import (
    emit_document_topic_match_events,
    emit_study_agenda_events,
    emit_topic_match_events,
)

UTC = datetime.timezone.utc

# Bill numbers still need a wide per-run space: `ON CONFLICT DO NOTHING`
# against a number some other run COMMITTED would silently hand back that
# bill's title. This module owns 2_000_000_000..2_099_999_999 — clear of
# test_tenant_watch (1_0xx_xxx_xxx) and test_interim_events (7x_xxx_xxx), and
# inside int4, which `bills.bill_number` is.
_MODULE_BASE = 2_000_000_000
_SLOT_STRIDE = 10_000_000


def _measure(run: str, slot: int) -> str:
    if not 0 <= slot <= 9:
        raise ValueError("slot must stay single-digit to remain within int4")
    return f"HB{_MODULE_BASE + slot * _SLOT_STRIDE + int(run, 16) % _SLOT_STRIDE}"


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(UTC)


async def _session_id(db) -> uuid.UUID:
    """The shared 2025R/AR session, created if this is a fresh database."""
    sid = (
        await db.execute(
            text("SELECT id FROM sessions WHERE code='2025R' AND jurisdiction='AR'")
        )
    ).scalar()
    if sid is not None:
        return sid
    sid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
            "VALUES (:i, '2025R', 2025, 'regular', '2025R Session', 'AR')"
        ),
        {"i": sid},
    )
    return sid


async def _seed_bill(db, bill_number: str, *, title: str, subtitle=None) -> uuid.UUID:
    sid = await _session_id(db)
    bid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, "
            " bill_number, title, subtitle, disposition, introduced_date) "
            "VALUES (:i, :s, :b, 'H', 'HB', :n, :t, :st, 'pending', CURRENT_DATE) "
            "ON CONFLICT (session_id, bill_id) DO NOTHING"
        ),
        {
            "i": bid, "s": sid, "b": bill_number, "n": int(bill_number[2:]),
            "t": title, "st": subtitle,
        },
    )
    got = (
        await db.execute(
            text("SELECT id FROM bills WHERE session_id=:s AND bill_id=:b"),
            {"s": sid, "b": bill_number},
        )
    ).scalar()
    if got != bid:
        raise AssertionError(
            f"bill_id {bill_number} was already claimed; the seed namespace collided"
        )
    return bid


async def _seed_topic_sub(db, terms, *, exclude_terms=None) -> uuid.UUID:
    sub = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO tenant_watch_subscriptions "
            "  (id, tenant_key, watchlist_id, item_type, jurisdiction, "
            "   topic_terms, exclude_terms, created_at) "
            "VALUES (:i, :tk, 'wl-b', 'topic', 'AR', CAST(:t AS jsonb), "
            "        CAST(:x AS jsonb), :c)"
        ),
        {
            "i": sub, "tk": f"wb_{sub.hex[:12]}", "t": json.dumps(terms),
            "x": None if exclude_terms is None else json.dumps(exclude_terms),
            # Backdated so the bills seeded after it clear the no-backfill gate.
            "c": _utcnow() - datetime.timedelta(hours=1),
        },
    )
    return sub


async def _seed_committee(db, name: str) -> uuid.UUID:
    sid = await _session_id(db)
    cid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO committees (id, session_id, name, chamber) "
            "VALUES (:i, :s, :n, 'H')"
        ),
        {"i": cid, "s": sid, "n": name},
    )
    return cid


async def _seed_meeting(db, committee_id, *, agenda_text: str, location: str):
    mid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO scheduled_meetings "
            "  (id, arkleg_meeting_id, committee_id, meeting_date, location, "
            "   is_legislative, is_cancelled, agenda_pdf_url, "
            "   agenda_pdf_fetched_at, agenda_pdf_content_hash, agenda_text) "
            "VALUES (:i, :a, :c, :d, :loc, true, false, :url, now(), :h, :txt)"
        ),
        {
            "i": mid, "a": f"WB-{mid.hex[:10]}", "c": committee_id,
            "d": _utcnow() + datetime.timedelta(days=3), "loc": location,
            "url": f"https://arkleg.example/{mid.hex[:8]}.pdf",
            "h": mid.hex[:8] * 8, "txt": agenda_text,
        },
    )
    return mid


async def _seed_document(db, meeting_id, *, label: str, body: str) -> uuid.UUID:
    doc = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO meeting_documents "
            "  (id, meeting_id, label, url, file_type, item_order, "
            "   text_content, char_count, extract_status, extracted_at) "
            "VALUES (:i, :m, :l, :u, 'PDF', 1, :t, :c, 'ok', now())"
        ),
        {
            "i": doc, "m": meeting_id, "l": label,
            "u": f"https://x/{doc.hex[:10]}.pdf", "t": body, "c": len(body),
        },
    )
    return doc


async def _matched_bill_ids(db, sub) -> set:
    rows = (
        await db.execute(
            text(
                "SELECT bill_id FROM alert_events "
                "WHERE subscription_item_id = :s AND event_type = 'topic_match'"
            ),
            {"s": sub},
        )
    ).all()
    return {r[0] for r in rows}


async def _payloads(db, sub, event_type="topic_match") -> list:
    rows = (
        await db.execute(
            text(
                "SELECT payload FROM alert_events "
                "WHERE subscription_item_id = :s AND event_type = :e"
            ),
            {"s": sub, "e": event_type},
        )
    ).all()
    return [json.loads(r[0]) if isinstance(r[0], str) else r[0] for r in rows]


# ── the two production false positives ─────────────────────────────────────


@pytest.mark.asyncio
async def test_short_term_does_not_match_inside_a_longer_word(db):
    """`ems` fired on "items"/"problems"/"systems". It must not."""
    run = uuid.uuid4().hex[:8]
    sub = await _seed_topic_sub(db, ["ems"])
    inside = await _seed_bill(
        db, _measure(run, 0),
        title="An act concerning delivery systems and related problems",
    )
    standalone = await _seed_bill(
        db, _measure(run, 1),
        title="An act concerning EMS provider reimbursement",
    )

    await emit_topic_match_events(db)

    matched = await _matched_bill_ids(db, sub)
    assert inside not in matched, "ems matched inside systems/problems"
    assert standalone in matched, "ems stopped matching a standalone EMS"


@pytest.mark.asyncio
async def test_ems_does_not_match_inside_a_longer_word_in_a_document(db):
    """Same rule on the document-text emitter, where the FP was observed."""
    run = uuid.uuid4().hex[:8]
    sub = await _seed_topic_sub(db, ["ems"])
    cid = await _seed_committee(db, f"WB Aging {run}")
    meeting = await _seed_meeting(
        db, cid, agenda_text=f"Aging council agenda {run}", location="Room B, MAC",
    )
    noisy = await _seed_document(
        db, meeting, label=f"Exhibit F Alzheimers {run}",
        body=(
            "The council reviewed the care systems, the funding problems, "
            "and several items the members raised themselves."
        ),
    )
    real = await _seed_document(
        db, meeting, label=f"Exhibit G EMS {run}",
        body="Rural EMS staffing was discussed at length.",
    )

    await emit_document_topic_match_events(db)

    docs = {p["document_id"] for p in await _payloads(db, sub)}
    assert str(noisy) not in docs, "ems matched systems/problems/items/themselves"
    assert str(real) in docs, "ems stopped matching a standalone EMS"


@pytest.mark.asyncio
async def test_mac_does_not_match_the_meeting_room(db):
    """`mac` fired on the room, not the content.

    "Room A, MAC" is a whole word, so word boundaries alone let this through.
    The room string is cut from the agenda match text instead.
    """
    run = uuid.uuid4().hex[:8]
    header = (
        "Notice: Silence your cell phones. AGENDA Joint Budget Committee "
        "Tuesday, April 14, 2026 9:00 AM Room A, MAC Little Rock, Arkansas"
    )
    sub = await _seed_topic_sub(db, ["mac"])
    room_only = await _seed_meeting(
        db, await _seed_committee(db, f"WB Budget {run}"),
        agenda_text=f"{header} Review of appropriations {run}.",
        location="Room A, MAC",
    )
    real = await _seed_meeting(
        db, await _seed_committee(db, f"WB Pharmacy {run}"),
        agenda_text=(
            f"{header} Testimony on MAC list appeals and pharmacy "
            f"reimbursement {run}."
        ),
        location="Room A, MAC",
    )

    await emit_study_agenda_events(db)

    fired = {
        p["scheduled_meeting_id"]
        for p in await _payloads(db, sub, "agenda_published")
    }
    assert str(room_only) not in fired, "mac matched the room designator"
    assert str(real) in fired, "mac stopped matching a real MAC-list agenda"


@pytest.mark.asyncio
async def test_ai_does_not_match_chair_or_maintain(db):
    """`ai` is a live saved term; "chair" alone appears 435 times in the
    agenda corpus. Boundaries must silence all of it and keep bare AI."""
    run = uuid.uuid4().hex[:8]
    sub = await _seed_topic_sub(db, ["ai"])
    noisy = await _seed_bill(
        db, _measure(run, 2),
        title="An act to maintain the chair of the campaign finance board",
        subtitle="Concerning aid available to certain claims and training",
    )
    real = await _seed_bill(
        db, _measure(run, 3),
        title="An act concerning AI in state procurement",
    )

    await emit_topic_match_events(db)

    matched = await _matched_bill_ids(db, sub)
    assert noisy not in matched, "ai matched chair/maintain/campaign/aid"
    assert real in matched, "ai stopped matching a standalone AI"


# ── things a boundary rule could break ─────────────────────────────────────


@pytest.mark.asyncio
async def test_multi_word_terms_still_match_including_plurals(db):
    """`real estate` and `data center` are live saved terms. Bill titles say
    "data centers", so the plural has to keep matching or the fix trades a
    false positive for a silent miss."""
    run = uuid.uuid4().hex[:8]
    sub = await _seed_topic_sub(db, ["real estate", "data center"])
    singular = await _seed_bill(
        db, _measure(run, 4),
        title="An act concerning real estate transfer taxes",
    )
    plural = await _seed_bill(
        db, _measure(run, 5),
        title="An act to regulate data centers in this state",
    )
    # A phrase's own edges are boundaries too: "unreal estates" is not
    # "real estate".
    glued = await _seed_bill(
        db, _measure(run, 6),
        title="An act concerning unreal estates and undata centering",
    )

    await emit_topic_match_events(db)

    matched = await _matched_bill_ids(db, sub)
    assert singular in matched
    assert plural in matched, "data center stopped matching data centers"
    assert glued not in matched


@pytest.mark.asyncio
async def test_regex_metacharacters_in_a_term_are_inert(db):
    """Terms come from a public signup form. A term full of metacharacters
    must match literally, must not act as a pattern, and must not error the
    whole emitter — an unescaped `[data center` is not a valid regex at all,
    so a live one would take down every other subscriber's alerts with it."""
    run = uuid.uuid4().hex[:8]
    sub = await _seed_topic_sub(
        db, ["section 5(a)", "[data center", "a)b", ".*", "c:\\windows", "-"],
    )
    literal = await _seed_bill(
        db, _measure(run, 7),
        title="An act amending section 5(a) of the code",
    )
    # `section 5(a)` as a live regex would match this through the group.
    as_pattern = await _seed_bill(
        db, _measure(run, 8),
        title="An act amending section 5a of the code",
    )

    emitted = await emit_topic_match_events(db)
    assert isinstance(emitted, int)

    matched = await _matched_bill_ids(db, sub)
    assert literal in matched, "an escaped term stopped matching literally"
    assert as_pattern not in matched, "the term behaved as a regex"

    # Scoped to the seeded bill on purpose: the emitter also scans bills
    # another checkout committed to the shared DB, and `-` legitimately
    # matches a hyphen in any of them.
    terms = (
        await db.execute(
            text(
                "SELECT payload->'matched_terms' FROM alert_events "
                "WHERE subscription_item_id = :s AND bill_id = :b"
            ),
            {"s": sub, "b": literal},
        )
    ).scalar()
    if isinstance(terms, str):
        terms = json.loads(terms)
    assert terms == ["section 5(a)"], (
        "a metacharacter term matched something it should not have"
    )


@pytest.mark.asyncio
async def test_exclusions_still_beat_a_positive_match(db):
    """Unchanged behavior, re-pinned because exclusions run through the same
    pattern builder as positive terms now."""
    run = uuid.uuid4().hex[:8]
    sub = await _seed_topic_sub(db, ["hemp"], exclude_terms=["resolution"])
    excluded = await _seed_bill(
        db, _measure(run, 9),
        title="A resolution honoring the hemp growers of this state",
    )
    kept = await _seed_bill(
        db, f"HB{_MODULE_BASE - 1 - int(run, 16) % _SLOT_STRIDE}",
        title="An act concerning hemp product labeling",
    )

    await emit_topic_match_events(db)

    matched = await _matched_bill_ids(db, sub)
    assert excluded not in matched, "exclusion lost to the positive term"
    assert kept in matched
