"""Selections captured at signup: stashed, applied on confirmation, bounded.

The alert picker on stategov.io asks a visitor what to watch and how loud each
row should be. `POST /api/email/subscribers` now accepts all of it. What these
prove, in order:

  1. A payload sent at signup is STASHED, not applied, and the confirmation
     click is what turns it into real targeting the emitters read.
  2. A payload can never touch an address that already has a subscriber row.
     This is the whole security design: anyone can type anyone's address into a
     public form.
  3. A suppressed address is not resurrected by a payload either.
  4. Oversized and malformed payloads are rejected WHOLE, and the address still
     gets its confirmation email.
  5. The response body and status never vary, across every case above. Any
     variation re-opens the enumeration hole the route exists to avoid.
  6. An unconfirmed subscriber with selections still receives nothing.
  7. Exclusions suppress a topic match at emission time.

Ground truth throughout is the database and the outbox, never what the page
says back.
"""

import datetime
import json
import uuid
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.db import get_session
from legtrack_platform.email_links import PURPOSE_CONFIRM, sign_email_token
from legtrack_platform.email_subscribers import (
    CADENCE_OFF,
    DEFAULT_EVENT_CADENCES,
    MAX_WATCH_TERM_LENGTH,
    MAX_WATCH_TERMS,
    subscriber_tenant_key,
)
from legtrack_platform.main import app
from legtrack_platform.workers import alert_events as emitters
from legtrack_platform.workers import notifier
from tests.conftest import TEST_DB_URL
from tests.test_email_subscribers import (
    TEST_DB_DSN,
    _add_event,
    _create_subscriber,
    _dispatched,
    _patch,
    _patch_signup,
    _reset_subscribers,
    _seed_committee,
    _suppress,
)

SIGNUP = "/api/email/subscribers"
PENDING_BODY = {"status": "pending_confirmation"}

# What the picker posts with its shipped defaults on the loudness screen.
PICKER_ROWS = {
    "row_agendas": "daily",
    "row_hearings": "immediate",
    "row_documents": CADENCE_OFF,
    "row_bill_moves": "daily",
    "row_amendments": "daily",
    "row_topics": "immediate",
}


@pytest_asyncio.fixture(autouse=True)
async def _isolation():
    """No subscriber exists before or after any test in this file.

    Same reason test_email_subscribers does it: cadence leaks between tests
    because the retirement horizon widens to cover the longest cadence anywhere
    in the database.
    """
    await _reset_subscribers()
    yield
    await _reset_subscribers()


@pytest.fixture
def public_client():
    """A client with the DB dep wired and NOTHING else overridden.

    Auth is deliberately left in place: "works with no login" is the whole
    point of this surface, and not overriding the auth dep is what proves the
    routes never touch it.
    """

    async def _override_session():
        engine = create_async_engine(TEST_DB_URL, future=True)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with session_factory() as s:
                yield s
        finally:
            await engine.dispose()

    app.dependency_overrides[get_session] = _override_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_session, None)


async def _row(email: str) -> asyncpg.Record | None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetchrow(
            "SELECT id, tenant_key, confirmed_at, event_cadences::text AS cadences, "
            "       pending_preferences::text AS pending "
            "FROM email_subscribers WHERE lower(email) = $1",
            email,
        )
    finally:
        await conn.close()


async def _watch_rows(tenant_key: str) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(
            "SELECT item_type, committee_id, topic_terms::text AS terms, "
            "       exclude_terms::text AS excluded "
            "FROM tenant_watch_subscriptions WHERE tenant_key = $1",
            tenant_key,
        )
    finally:
        await conn.close()


# ── 1. Stashed at signup, applied at confirmation ─────────────────────────


@pytest.mark.asyncio
async def test_signup_stashes_selections_and_confirmation_applies_them(
    public_client, monkeypatch
):
    """THE STORY. Everything the picker collects survives the round trip, and
    it becomes targeting the emitters actually read rather than a note on the
    subscriber row."""
    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"pick_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        committee_id = await _seed_committee(conn, f"Picker Committee {run}")
    finally:
        await conn.close()

    r = public_client.post(
        SIGNUP,
        data={
            "email": email,
            **PICKER_ROWS,
            "row_agendas": "weekly",
            "committees": [str(committee_id)],
            "topic_terms": "Broadband\n\ncertificate of need\n",
            "exclusions": "Resolutions honoring people",
            "source": "stategov.io/alerts",
        },
    )
    assert r.status_code == 200
    assert r.json() == PENDING_BODY

    row = await _row(email)
    assert row is not None
    assert row["confirmed_at"] is None
    # STASHED, not applied. No targeting exists yet, because nobody has proven
    # they own this mailbox.
    assert await _watch_rows(row["tenant_key"]) == []
    # And the live cadence map is still the signup default, untouched by the
    # payload sitting next to it.
    assert json.loads(row["cadences"]) == {
        k: v for k, v in DEFAULT_EVENT_CADENCES.items() if v != CADENCE_OFF
    }
    pending = json.loads(row["pending"])
    assert pending["committees"] == [str(committee_id)]
    assert pending["topic_terms"] == ["broadband", "certificate of need"]
    assert pending["exclusions"] == ["resolutions honoring people"]
    assert pending["source"] == "stategov.io/alerts"

    # The click that proves the mailbox is theirs.
    token = sign_email_token(email, PURPOSE_CONFIRM)
    r = public_client.post(f"/api/email/confirm?token={token}")
    assert r.status_code == 200

    row = await _row(email)
    assert row["confirmed_at"] is not None
    # Cleared, so a second click cannot replay it over later changes.
    assert row["pending"] is None
    cadences = json.loads(row["cadences"])
    assert cadences["agenda_published"] == "weekly"
    assert cadences["agenda_revised"] == "weekly"
    assert cadences["hearing_scheduled"] == "immediate"
    assert cadences["status_changed"] == "daily"
    assert cadences["topic_match"] == "immediate"
    # `off` stores as absence, exactly as it does on the preferences page.
    assert "document_added" not in cadences

    rows = await _watch_rows(row["tenant_key"])
    committees = [r for r in rows if r["item_type"] == "committee"]
    topics = [r for r in rows if r["item_type"] == "topic"]
    assert [c["committee_id"] for c in committees] == [committee_id]
    assert len(topics) == 1
    assert json.loads(topics[0]["terms"]) == ["broadband", "certificate of need"]
    assert json.loads(topics[0]["excluded"]) == ["resolutions honoring people"]


@pytest.mark.asyncio
async def test_confirming_twice_does_not_replay_the_signup_payload(
    public_client, monkeypatch
):
    """A second click on the same link must not undo what the person changed
    afterwards. Mail clients prefetch, providers retry, people click twice."""
    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"twice_{run}@example.com"

    public_client.post(
        SIGNUP, data={"email": email, **PICKER_ROWS, "topic_terms": "broadband"}
    )
    token = sign_email_token(email, PURPOSE_CONFIRM)
    public_client.post(f"/api/email/confirm?token={token}")

    row = await _row(email)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Stand in for the person editing their preferences after confirming.
        await conn.execute(
            "UPDATE tenant_watch_subscriptions SET topic_terms = $2::jsonb "
            "WHERE tenant_key = $1 AND item_type = 'topic'",
            row["tenant_key"], json.dumps(["water"]),
        )
    finally:
        await conn.close()

    public_client.post(f"/api/email/confirm?token={token}")

    topics = [r for r in await _watch_rows(row["tenant_key"]) if r["item_type"] == "topic"]
    assert json.loads(topics[0]["terms"]) == ["water"]


@pytest.mark.asyncio
async def test_a_committee_that_no_longer_exists_does_not_sink_the_rest(
    public_client, monkeypatch
):
    """A signup can sit unconfirmed across a session roll, which seats new
    committee rows with new ids. Dropping the stale one keeps every other
    choice; refusing the whole apply would throw them away."""
    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"stale_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        real = await _seed_committee(conn, f"Real Committee {run}")
    finally:
        await conn.close()
    ghost = uuid.uuid4()

    public_client.post(
        SIGNUP,
        data={
            "email": email,
            **PICKER_ROWS,
            "committees": [str(real), str(ghost)],
            "topic_terms": "broadband",
        },
    )
    token = sign_email_token(email, PURPOSE_CONFIRM)
    public_client.post(f"/api/email/confirm?token={token}")

    row = await _row(email)
    rows = await _watch_rows(row["tenant_key"])
    assert [r["committee_id"] for r in rows if r["item_type"] == "committee"] == [real]
    topics = [r for r in rows if r["item_type"] == "topic"]
    assert json.loads(topics[0]["terms"]) == ["broadband"]


@pytest.mark.asyncio
async def test_json_and_form_encodings_stash_the_same_payload(
    public_client, monkeypatch
):
    """Form-encoded is canonical because the no-JavaScript path posts it
    natively. JSON is accepted with the same field names, and the two must not
    be able to mean different things."""
    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    as_form = f"form_{run}@example.com"
    as_json = f"json_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        committee_id = await _seed_committee(conn, f"Both Encodings {run}")
    finally:
        await conn.close()

    public_client.post(
        SIGNUP,
        data={
            "email": as_form,
            **PICKER_ROWS,
            "committees": [str(committee_id)],
            "topic_terms": "broadband\ncertificate of need",
            "exclusions": "resolutions honoring people",
            "source": "stategov.io/alerts",
        },
    )
    public_client.post(
        SIGNUP,
        json={
            "email": as_json,
            "rows": {
                "agendas": "daily",
                "hearings": "immediate",
                "documents": CADENCE_OFF,
                "bill_moves": "daily",
                "amendments": "daily",
                "topics": "immediate",
            },
            "committees": [str(committee_id)],
            "topic_terms": ["broadband", "certificate of need"],
            "exclusions": ["resolutions honoring people"],
            "source": "stategov.io/alerts",
        },
    )

    form_row, json_row = await _row(as_form), await _row(as_json)
    assert json.loads(form_row["pending"]) == json.loads(json_row["pending"])


# ── 2. A payload can never touch an existing subscriber ───────────────────


@pytest.mark.asyncio
async def test_selections_at_signup_never_touch_an_existing_subscriber(
    public_client, monkeypatch
):
    """The security design, stated as a test. A stranger posting a paying
    subscriber's address with a hostile payload changes NOTHING: not their
    cadences, not their committees, not their terms, and it does not even leave
    a pending payload that a later confirmation click could apply."""
    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"victim_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid, tenant_key = await _create_subscriber(
            conn, email, cadences={"hearing_scheduled": "immediate"}
        )
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions "
            "  (id, tenant_key, item_type, jurisdiction, topic_terms) "
            "VALUES ($1, $2, 'topic', 'AR', $3::jsonb)",
            uuid.uuid4(), tenant_key, json.dumps(["broadband"]),
        )
    finally:
        await conn.close()

    r = public_client.post(
        SIGNUP,
        data={
            "email": email,
            "row_agendas": CADENCE_OFF,
            "row_hearings": CADENCE_OFF,
            "row_documents": CADENCE_OFF,
            "row_bill_moves": CADENCE_OFF,
            "row_amendments": CADENCE_OFF,
            "row_topics": CADENCE_OFF,
            "topic_terms": "something they never asked for",
        },
    )
    assert r.status_code == 200
    assert r.json() == PENDING_BODY

    row = await _row(email)
    assert row["id"] == sid
    # Their loudness setting survives the attempt to mute them.
    assert json.loads(row["cadences"]) == {"hearing_scheduled": "immediate"}
    # Nothing is queued for a future confirmation to apply, either.
    assert row["pending"] is None
    topics = [r for r in await _watch_rows(tenant_key) if r["item_type"] == "topic"]
    assert json.loads(topics[0]["terms"]) == ["broadband"]


@pytest.mark.asyncio
async def test_a_suppressed_address_is_not_resurrected_by_a_payload(
    public_client, monkeypatch
):
    """Someone who unsubscribed says otherwise on their preferences page, not
    by a third party typing their address into a signup box with a rich
    payload attached."""
    sent = _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"gonepick_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _suppress(conn, email)
    finally:
        await conn.close()

    r = public_client.post(
        SIGNUP,
        data={"email": email, **PICKER_ROWS, "topic_terms": "broadband"},
    )
    assert r.status_code == 200
    assert r.json() == PENDING_BODY

    assert await _row(email) is None
    assert sent == []


# ── 3. Bounds ─────────────────────────────────────────────────────────────


BAD_PAYLOADS = {
    "too many terms": {
        "topic_terms": "\n".join(f"term{i}" for i in range(MAX_WATCH_TERMS + 1))
    },
    "too many exclusions": {
        "exclusions": "\n".join(f"term{i}" for i in range(MAX_WATCH_TERMS + 1))
    },
    "term too long": {"topic_terms": "x" * (MAX_WATCH_TERM_LENGTH + 1)},
    "committee is not a uuid": {"committees": ["../../etc/passwd"]},
    "cadence outside the enum": {"row_hearings": "hourly"},
    "cadence is an event type": {"row_topics": "topic_match"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("label", sorted(BAD_PAYLOADS))
async def test_an_oversized_or_malformed_payload_is_rejected_whole(
    public_client, monkeypatch, label
):
    """Rejected whole, never truncated. Storing a trimmed version of somebody's
    choices and then showing it back at confirmation would be claiming they
    asked for it.

    The signup itself still succeeds. The address gets its confirmation email
    and the shipped defaults, because refusing the signup over a bad payload
    would tell someone we did not send mail we did send.
    """
    sent = _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"bad_{run}@example.com"

    r = public_client.post(
        SIGNUP, data={"email": email, **PICKER_ROWS, **BAD_PAYLOADS[label]}
    )
    assert r.status_code == 200
    assert r.json() == PENDING_BODY

    row = await _row(email)
    assert row is not None
    assert row["pending"] is None
    assert json.loads(row["cadences"]) == {
        k: v for k, v in DEFAULT_EVENT_CADENCES.items() if v != CADENCE_OFF
    }
    assert sent == [email]

    # And confirming applies nothing rather than half of it.
    token = sign_email_token(email, PURPOSE_CONFIRM)
    public_client.post(f"/api/email/confirm?token={token}")
    assert await _watch_rows(row["tenant_key"]) == []


@pytest.mark.asyncio
async def test_a_full_committee_roster_is_under_the_cap(public_client, monkeypatch):
    """The picker offers "add all" per chamber and the live roster carries 84
    committees, so the cap has to sit above a real power user rather than
    rejecting one."""
    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"allcommittees_{run}@example.com"

    ids = [str(uuid.uuid4()) for _ in range(84)]
    public_client.post(
        SIGNUP, data={"email": email, **PICKER_ROWS, "committees": ids}
    )

    row = await _row(email)
    assert json.loads(row["pending"])["committees"] == ids


@pytest.mark.asyncio
async def test_a_long_source_is_truncated_rather_than_sinking_the_payload(
    public_client, monkeypatch
):
    """`source` is our own provenance metadata, not one of the person's
    choices. Throwing away their committees over it would be absurd."""
    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"src_{run}@example.com"

    public_client.post(
        SIGNUP,
        data={
            "email": email,
            **PICKER_ROWS,
            "topic_terms": "broadband",
            "source": "s" * 400,
        },
    )

    pending = json.loads((await _row(email))["pending"])
    assert pending["topic_terms"] == ["broadband"]
    assert len(pending["source"]) == 64


# ── 4. The response never varies ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_response_is_identical_across_every_outcome(
    public_client, monkeypatch
):
    """One body, one status code, whatever happened. This is the property that
    stops the route being an oracle for who is subscribed, and adding a payload
    to it is exactly the kind of change that would quietly regress it."""
    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    known = f"known_{run}@example.com"
    gone = f"gonevary_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _create_subscriber(conn, known, cadences={"topic_match": "immediate"})
        await _suppress(conn, gone)
    finally:
        await conn.close()

    selections = {**PICKER_ROWS, "topic_terms": "broadband"}
    cases = [
        {"email": "not-an-email", **selections},
        {"email": gone, **selections},
        {"email": known, **selections},
        {"email": f"new_{run}@example.com", **selections},
        # Over a cap: the payload is dropped, and the answer is unchanged.
        {
            "email": f"huge_{run}@example.com",
            "topic_terms": "\n".join(f"t{i}" for i in range(MAX_WATCH_TERMS + 5)),
        },
        # No selections at all, which is what the site posts today.
        {"email": f"plain_{run}@example.com"},
    ]

    seen = set()
    for case in cases:
        r = public_client.post(SIGNUP, data=case)
        seen.add((r.status_code, json.dumps(r.json(), sort_keys=True)))
    assert seen == {(200, json.dumps(PENDING_BODY, sort_keys=True))}


# ── 5. Double opt-in still holds ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_unconfirmed_subscriber_with_selections_receives_nothing(
    db, public_client, monkeypatch
):
    """Selections may be stored before confirmation. They must not cause mail.

    Belt and braces: the payload creates no targeting until the click, AND the
    send-time gate withholds anything addressed to an unconfirmed subscriber
    even if a row reached the outbox some other way.
    """
    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"quiet_{run}@example.com"

    public_client.post(
        SIGNUP,
        data={"email": email, **PICKER_ROWS, "topic_terms": "broadband"},
    )
    row = await _row(email)
    assert row["confirmed_at"] is None
    assert await _watch_rows(row["tenant_key"]) == []

    sends = _patch(monkeypatch)
    now = datetime.datetime.now(datetime.UTC)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill = uuid.uuid4()
        sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2025R'")
        if sid is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name) "
                "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
                sid,
            )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, "
            "  bill_number, title, disposition) "
            "VALUES ($1, $2, $3, 'H', 'HB', 8811, 'An act concerning broadband', "
            "        'pending')",
            bill, sid, f"HB88{run[:2]}",
        )
        eid = await _add_event(
            conn, row["tenant_key"], bill, "hearing_scheduled", now
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is False
        await conn.execute("DELETE FROM alert_events WHERE bill_id = $1", bill)
        await conn.execute("DELETE FROM bills WHERE id = $1", bill)
    finally:
        await conn.close()
    assert sends["n"] == 0


# ── 6. Exclusions actually filter ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_exclusion_suppresses_a_topic_match(db):
    """"Don't tell me about" has to beat the broad term that dragged them in,
    or it is not worth saying. Asserted against the real emitter."""
    run = uuid.uuid4().hex[:8]
    email = f"excl_{run}@example.com"
    term = f"zzexcl{run}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _, tenant_key = await _create_subscriber(
            conn, email, cadences={"topic_match": "immediate"}
        )
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions "
            "  (id, tenant_key, item_type, jurisdiction, topic_terms, exclude_terms) "
            "VALUES ($1, $2, 'topic', 'AR', $3::jsonb, $4::jsonb)",
            uuid.uuid4(), tenant_key, json.dumps([term]),
            json.dumps(["honoring"]),
        )
        sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2025R'")
        if sid is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name) "
                "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
                sid,
            )
        wanted, skipped = uuid.uuid4(), uuid.uuid4()
        # emit_topic_match_events only fires for bills introduced on or after
        # the subscription's day (Central time), so date both filings today.
        filed = datetime.datetime.now(ZoneInfo("America/Chicago")).date()
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, "
            "  bill_number, title, disposition, introduced_date) "
            "VALUES ($1, $2, $3, 'H', 'HB', 9921, $4, 'pending', $5)",
            wanted, sid, f"HB77{run[:2]}", f"An act concerning {term} matters",
            filed,
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, "
            "  bill_number, title, disposition, introduced_date) "
            "VALUES ($1, $2, $3, 'H', 'HB', 9922, $4, 'pending', $5)",
            skipped, sid, f"HB78{run[:2]}",
            f"A resolution honoring the {term} committee", filed,
        )
    finally:
        await conn.close()

    await emitters.emit_topic_match_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT count(*) FROM alert_events WHERE tenant_key = $1 "
            "AND event_type = 'topic_match' AND bill_id = $2",
            tenant_key, wanted,
        ) == 1
        # Matched the watch term AND an exclusion. Exclusion wins.
        assert await conn.fetchval(
            "SELECT count(*) FROM alert_events WHERE tenant_key = $1 "
            "AND event_type = 'topic_match' AND bill_id = $2",
            tenant_key, skipped,
        ) == 0
        await conn.execute(
            "DELETE FROM alert_events WHERE bill_id = ANY($1::uuid[])",
            [wanted, skipped],
        )
        await conn.execute(
            "DELETE FROM bills WHERE id = ANY($1::uuid[])", [wanted, skipped]
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_a_subscriber_can_remove_an_exclusion_from_the_preferences_page(
    public_client, monkeypatch
):
    """A choice that can be made at signup and never unmade is a trap, so the
    preferences page renders exclusions as an editable box like the terms."""
    from legtrack_platform.email_links import PURPOSE_PREFERENCES

    _patch_signup(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"unexcl_{run}@example.com"

    public_client.post(
        SIGNUP,
        data={
            "email": email,
            **PICKER_ROWS,
            "topic_terms": "broadband",
            "exclusions": "resolutions honoring people",
        },
    )
    public_client.post(
        f"/api/email/confirm?token={sign_email_token(email, PURPOSE_CONFIRM)}"
    )
    row = await _row(email)

    prefs = sign_email_token(email, PURPOSE_PREFERENCES)
    page = public_client.get(f"/api/email/preferences?token={prefs}")
    assert "name='exclusions'" in page.text
    assert "resolutions honoring people" in page.text

    r = public_client.post(
        f"/api/email/preferences?token={prefs}",
        data={
            "action": "save",
            **{k: v for k, v in PICKER_ROWS.items()},
            "topic_terms": "broadband",
            "exclusions": "",
        },
    )
    assert r.status_code == 200

    topics = [
        t for t in await _watch_rows(row["tenant_key"]) if t["item_type"] == "topic"
    ]
    assert json.loads(topics[0]["excluded"]) == []
    assert json.loads(topics[0]["terms"]) == ["broadband"]


# ── Lockstep guard ────────────────────────────────────────────────────────


def test_the_signup_defaults_match_the_pickers_shipped_defaults():
    """The marketing picker readback promises "one roundup most mornings, plus
    a heads-up the moment a hearing moves or your topics come up", and it says
    that on the strength of THIS map. The two are load-bearing together: if
    this changes and the site does not, the site is describing a subscription
    nobody has.
    """
    from legtrack_platform.api.email_prefs import ALERT_ROWS

    shipped = {
        "agendas": "daily",
        "hearings": "immediate",
        "documents": CADENCE_OFF,
        "bill_moves": "daily",
        "amendments": "daily",
        "topics": "immediate",
        # Account-only rows (email_prefs.POLICY_ONLY_ROWS): never on the
        # picker, and off for an email-only subscriber.
        "watchlist_additions": CADENCE_OFF,
        "new_bills": CADENCE_OFF,
    }
    for row_key, _label, event_types in ALERT_ROWS:
        for event_type in event_types:
            assert DEFAULT_EVENT_CADENCES[event_type] == shipped[row_key], row_key
    assert sorted(shipped) == sorted(k for k, _l, _t in ALERT_ROWS)


def test_subscriber_tenant_keys_stay_reserved():
    """Everything above writes watch rows under a `sub:` key. If that prefix
    ever stopped being applied, a signup payload would be writing into an app
    tenant's watchlist."""
    sid = uuid.uuid4()
    assert subscriber_tenant_key(sid).startswith("sub:")
