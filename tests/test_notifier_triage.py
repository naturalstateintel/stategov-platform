"""Amendment triage in email and SMS alerts (W87C).

The W79A triage signal (`amendment_triage.classify_amendment_text`) rides into
amendment alerts as a "[Substantive]" / "[Technical]" / "[Cosmetic]" tag in the
headline (and so the subject line and the text message) plus the triage summary
under the heading. Proves:

  1. Each level renders in the subject, HTML and plain-text bodies, escaped,
     with no em or en dash anywhere in the copy.
  2. SMS carries the tag and stays inside the 320-character cap.
  3. No extracted text (missing row, error status, blank text) or a malformed
     payload triage means no tag, and the alert still goes out.
  4. A batch of amendment events costs ONE amendment text lookup, not one per
     event.
  5. The W78B plan gates still hold: a Free account's amendment alert is
     retired unsent and a Free organization's text is suppressed.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import types
import uuid
from datetime import UTC, timedelta

import asyncpg
import pytest
from sqlalchemy import text as sql

from legtrack_platform import entitlements as ent
from legtrack_platform.amendment_triage import AmendmentTriage, classify_amendment_text
from legtrack_platform.workers import notification_router as nr
from legtrack_platform.workers import notifier
from tests import test_alert_channels_wave_c as wave_c
from tests.conftest import TEST_DB_DSN
from tests.test_alert_channels_wave_c import FakeSms, _org_with, _phone, _q, _rows, _user
from tests.test_notifier_policy import _create_user, _patch
from tests.test_tier_entitlements import free_solo, plans  # noqa: F401  (fixtures)

# Autouse cleanup from the alert channel tests: earlier routing is settled and
# the events, users and organizations a test registers are removed after it.
_clean_slate = wave_c._clean_slate
rdb = wave_c.rdb

HEADER = (
    "*XYZ123* 03/10/2025 10:15:20 AM XYZ123\n"
    "Hall of the House of Representatives\n"
    "95th General Assembly - Regular Session, 2025\n"
    "Amendment No. 1 to House Bill No. 1001\n"
    "Amend House Bill No. 1001 as originally introduced:\n"
)
SUBSTANTIVE = HEADER + 'Page 2, line 14, delete "shall" and substitute "may"\n'
TECHNICAL = (
    HEADER
    + 'Page 2, line 1, delete "SECTION 5." and substitute "SECTION 4."\n'
    + "AND\n"
    + 'Page 2, line 12, delete "(c)" and substitute "(b)"\n'
)
COSMETIC = HEADER + "Add Representatives Doe and Roe as cosponsors of the bill.\n"
LEVEL_TEXTS = {"substantive": SUBSTANTIVE, "technical": TECHNICAL, "cosmetic": COSMETIC}
TAGS = ("[Substantive]", "[Technical]", "[Cosmetic]")
DASHES = ("\u2014", "\u2013")


def _triage(level: str) -> AmendmentTriage:
    t = classify_amendment_text(LEVEL_TEXTS[level])
    assert t is not None and t.level == level
    return t


def _row(event_type: str = "amendment_filed", payload: dict | None = None, **kw):
    now = datetime.datetime.now(UTC)
    base = {
        "amendment_number": "1",
        "chamber": "H",
        "filed_date": now.date().isoformat(),
    }
    fields = {
        "id": uuid.uuid4(),
        "bill_id": uuid.uuid4(),
        "event_type": event_type,
        "payload": base if payload is None else payload,
        "bill_number": "HB1001",
        "chamber": "H",
        "title": "Broadband <b>access</b> & rural service",
        "plain_caption": None,
        "session_code": "2025R",
        "status": "Filed",
        "last_action_date": None,
        "created_at": now,
    }
    fields.update(kw)
    return types.SimpleNamespace(**fields)


def _render(row, triage):
    item = notifier._normalize_or_skip(row, triage)
    assert item is not None
    rendered = notifier._render_digest([item], "lobbyist@example.com")
    assert rendered is not None
    return item, *rendered


# ── Email: subject, HTML and plain text ───────────────────────────────────


@pytest.mark.parametrize(
    ("level", "tag"),
    [("substantive", "[Substantive]"), ("technical", "[Technical]"), ("cosmetic", "[Cosmetic]")],
)
def test_amendment_email_carries_tag_and_summary(level, tag):
    triage = _triage(level)
    item, subject, html, body = _render(_row(), triage)

    assert item["triage_level"] == level
    assert item["headline"] == f"HB1001: {tag} Amendment 1 filed (pending adoption)"
    assert subject.startswith(f"HB1001: {tag} Amendment 1 filed")
    # Plain text: the tagged headline, then the summary directly under it.
    lines = body.splitlines()
    i = next(n for n, line in enumerate(lines) if tag in line)
    assert lines[i].startswith(f"• HB1001: {tag} Amendment 1 filed")
    assert lines[i + 1].strip() == triage.summary_line
    # HTML: the same tag and summary, and the raw title is escaped.
    assert tag in html
    assert notifier._esc(triage.summary_line) in html
    assert "<b>access</b>" not in html
    assert "Broadband &lt;b&gt;access&lt;/b&gt; &amp; rural service" in html
    for dash in DASHES:
        assert dash not in subject and dash not in body and dash not in html
    # Only this level's tag.
    assert [t for t in TAGS if t in subject + body] == [tag]


def test_agenda_amendment_and_adopted_action_are_tagged():
    triage = _triage("technical")
    _, subject, _, body = _render(
        _row(
            "agenda_amendment",
            {
                "amendment_number": "1",
                "chamber": "H",
                "filed_date": datetime.datetime.now(UTC).date().isoformat(),
                "meeting_date": (datetime.datetime.now(UTC) + timedelta(days=3)).isoformat(),
            },
        ),
        triage,
    )
    assert subject.startswith(
        "HB1001: [Technical] Amendment 1 filed (pending adoption) ahead of the hearing"
    )
    assert triage.summary_line in body

    adopted = _row(
        "important_action",
        {
            "action_id": str(uuid.uuid4()),
            "action_date": datetime.datetime.now(UTC).isoformat(),
            "action_description": "Amendment # 1 read and adopted.",
            "chamber": "H",
            "kind": "amendment_adopted",
            "label": "House Amendment 1 adopted",
        },
    )
    assert notifier._amendment_identity(adopted) == ("H", "1")
    item, subject, _, body = _render(adopted, _triage("substantive"))
    assert item["headline"] == "HB1001: [Substantive] House Amendment 1 adopted"
    assert subject.startswith("HB1001: [Substantive] House Amendment 1 adopted")


def test_payload_triage_is_escaped_and_dash_free():
    """A triage an emitter wrote into the payload is validated, escaped and de-dashed."""
    row = _row(
        payload={
            "amendment_number": "2",
            "chamber": "S",
            "filed_date": datetime.datetime.now(UTC).date().isoformat(),
            "triage": {
                "level": "substantive",
                "label": "Substantive",
                "reasons": ["Policy or penalty change"],
                "summary_line": "<script>alert(1)</script> & penalties \u2014 up \u2013 3",
                "operation_count": 1,
            },
        }
    )
    # No lookup is needed (or attempted: there is no session) for a supplied triage.
    found = asyncio.run(notifier.load_amendment_triage(None, [row]))
    assert found[row.id].level == "substantive"
    _, subject, html, body = _render(row, found[row.id])
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; penalties - up - 3" in html
    assert "<script>alert(1)</script> & penalties - up - 3" in body
    assert subject.startswith("HB1001: [Substantive] Amendment 2 filed")
    for dash in DASHES:
        assert dash not in subject and dash not in body and dash not in html


# ── SMS ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("level", ["substantive", "technical", "cosmetic"])
def test_sms_carries_tag_within_cap(level):
    item = notifier._digest_item(_row(), triage=_triage(level))
    url = "https://app.stategov.io/bills/HB1001?session=2025R"
    text = nr.render_sms([nr.AlertLine(item["headline"], url, "b1", "amendment_filed")])
    tag = f"[{level.capitalize()}]"
    assert text.startswith(f"StateGov: HB1001: {tag} Amendment 1 filed")
    assert len(text) <= nr.SMS_MAX_CHARS
    assert text.endswith(nr.SMS_FOOTER)


def test_sms_tag_survives_clipping():
    """The tag sits at the front of the news, so a clipped line keeps it."""
    long_label = "Amendment " + "9" * 400
    row = _row(payload={"amendment_number": "9" * 400, "chamber": "H", "filed_date": "2099-01-01"})
    item = notifier._digest_item(row, triage=_triage("substantive"))
    assert long_label in item["headline"]
    lines = [nr.AlertLine(item["headline"], None, "b1", "amendment_filed")]
    lines += [
        nr.AlertLine(f"HB{2000 + i}: [Cosmetic] Amendment {i} filed", None, f"b{i}", "amendment_filed")
        for i in range(2, 12)
    ]
    text = nr.render_sms(lines)
    assert len(text) <= nr.SMS_MAX_CHARS
    assert "HB1001: [Substantive] Amendment 9" in text
    single = nr.render_sms(lines[:1])
    assert len(single) <= nr.SMS_MAX_CHARS
    assert single.startswith("StateGov: HB1001: [Substantive] Amendment 9")


# ── Fail safe: no text, no badge ──────────────────────────────────────────


def test_missing_triage_renders_the_normal_alert():
    item, subject, html, body = _render(_row(), None)
    assert item["triage_level"] is None
    assert item["headline"] == "HB1001: Amendment 1 filed (pending adoption)"
    for tag in TAGS:
        assert tag not in subject and tag not in html and tag not in body
    assert "Substantive:" not in body and "Cosmetic only" not in body


def test_triage_never_tags_a_non_amendment_event():
    vote = _row(
        "vote_recorded",
        {"chamber": "H", "yeas": 80, "nays": 10, "vote_date": datetime.datetime.now(UTC).isoformat()},
    )
    item = notifier._digest_item(vote, triage=_triage("cosmetic"))
    assert item["triage_level"] is None
    assert not any(tag in item["headline"] for tag in TAGS)
    assert _triage("cosmetic").summary_line not in item["context_lines"]
    other = _row(
        "important_action",
        {"kind": "rules_suspended", "label": "Rules suspended", "action_description": "Rules suspended"},
    )
    assert notifier._amendment_identity(other) is None
    assert not any(tag in notifier._digest_item(other, triage=_triage("cosmetic"))["headline"] for tag in TAGS)


@pytest.mark.parametrize(
    "triage",
    [
        "cosmetic",
        {"level": "unknown", "label": "?", "reasons": [], "summary_line": "x", "operation_count": 0},
        {"level": "cosmetic"},  # incomplete: never trusted as cosmetic
        ["cosmetic"],
    ],
)
def test_malformed_payload_triage_is_ignored(triage):
    assert notifier._payload_triage({"triage": triage}) is None


def test_identity_needs_one_amendment_and_a_chamber():
    two = _row(
        "important_action",
        {
            "kind": "amendment_adopted",
            "chamber": "S",
            "action_description": "Amendments No. 1 and 2 read and adopted.",
            "label": "Senate Amendments 1 and 2 adopted",
        },
    )
    assert notifier._amendment_identity(two) is None
    assert notifier._amendment_identity(_row(payload={"amendment_number": "3"})) is None
    assert notifier._amendment_identity(_row(payload={"amendment_number": "03", "chamber": "S"})) == (
        "S",
        "3",
    )


def test_unextracted_text_is_never_classified():
    assert classify_amendment_text("") is None
    assert classify_amendment_text(None) is None


# ── DB-backed: batch lookup, end-to-end email, SMS, plan gates ────────────


async def _seed_bill_with_amendments(conn, texts: dict[tuple[str, str], tuple[str, str] | None]):
    """A fresh bill plus amendments; `texts` maps (chamber, number) to (text, status) or None."""
    sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2025R' LIMIT 1")
    if sid is None:
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
            "VALUES ($1, '2025R', 2025, 'regular', '2025R', 'AR')",
            sid,
        )
    bill = uuid.uuid4()
    n = 4_000_000 + uuid.uuid4().int % 900_000_000
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, "
        "disposition) VALUES ($1, $2, $3, 'H', 'HB', $4, 'Triage <b>bill</b>', 'pending')",
        bill,
        sid,
        f"HB{n}",
        n,
    )
    for (chamber, number), spec in texts.items():
        am = uuid.uuid4()
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status, filed_date) "
            "VALUES ($1, $2, $3, $4, 'filed', CURRENT_DATE)",
            am,
            bill,
            chamber,
            number,
        )
        if spec is not None:
            body, status = spec
            await conn.execute(
                "INSERT INTO amendment_texts (id, amendment_id, text_content, page_count, "
                "extract_status, extracted_at) VALUES ($1, $2, $3, 1, $4, now())",
                uuid.uuid4(),
                am,
                body,
                status,
            )
    return bill, f"HB{n}"


async def _drop_bill(bill) -> None:
    await _q("DELETE FROM alert_events WHERE bill_id = $1", bill)
    await _q("DELETE FROM amendments WHERE bill_id = $1", bill)
    await _q("DELETE FROM bills WHERE id = $1", bill)


async def _amendment_event(conn, bill, number, chamber="H", *, user_id=None, tenant_key=None):
    eid = uuid.uuid4()
    payload = {
        "amendment_number": number,
        "chamber": chamber,
        "filed_date": datetime.datetime.now(UTC).date().isoformat(),
    }
    await conn.execute(
        "INSERT INTO alert_events (id, user_id, tenant_key, bill_id, event_type, payload, created_at) "
        "VALUES ($1, $2, $3, $4, 'amendment_filed', $5::jsonb, now())",
        eid,
        user_id,
        tenant_key,
        bill,
        json.dumps(payload),
    )
    wave_c._MADE["events"].append(eid)
    return eid


class _CountingSession:
    """Proxy an AsyncSession and count statements that read amendment_texts."""

    def __init__(self, session) -> None:
        self._s = session
        self.text_lookups = 0

    async def execute(self, statement, *a, **k):
        if "amendment_texts" in str(statement):
            self.text_lookups += 1
        return await self._s.execute(statement, *a, **k)

    def __getattr__(self, name):
        return getattr(self._s, name)


@pytest.mark.asyncio
async def test_batch_lookup_is_one_query(db):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill, _ = await _seed_bill_with_amendments(
            conn,
            {
                ("H", "1"): (SUBSTANTIVE, "ok"),
                ("H", "2"): (TECHNICAL, "ok"),
                ("H", "3"): (COSMETIC, "ok"),
                ("S", "1"): ("", "error"),
                ("S", "2"): None,  # never extracted
                ("S", "3"): ("   \n", "ok"),  # blank text
            },
        )
        uid1 = await _create_user(conn, f"tri_a_{uuid.uuid4().hex[:8]}", email_enabled=True)
        uid2 = await _create_user(conn, f"tri_b_{uuid.uuid4().hex[:8]}", email_enabled=True)
        ev = {
            "h1a": await _amendment_event(conn, bill, "1", user_id=uid1),
            "h1b": await _amendment_event(conn, bill, "01", user_id=uid2),  # same amendment
            "h2": await _amendment_event(conn, bill, "2", user_id=uid1),
            "h3": await _amendment_event(conn, bill, "3", user_id=uid1),
            "s1": await _amendment_event(conn, bill, "1", "S", user_id=uid1),
            "s2": await _amendment_event(conn, bill, "2", "S", user_id=uid1),
            "s3": await _amendment_event(conn, bill, "3", "S", user_id=uid1),
        }
    finally:
        await conn.close()
    try:
        rows = (
            await db.execute(
                sql(nr._EVENT_ROWS_SQL), {"ids": list(ev.values())}
            )
        ).all()
        counting = _CountingSession(db)
        found = await notifier.load_amendment_triage(counting, rows)
        assert counting.text_lookups == 1
        assert {k: found[e].level for k, e in ev.items() if e in found} == {
            "h1a": "substantive",
            "h1b": "substantive",
            "h2": "technical",
            "h3": "cosmetic",
        }
        # Missing, failed and blank extractions get no triage at all.
        assert ev["s1"] not in found and ev["s2"] not in found and ev["s3"] not in found

        # A batch with no amendment events costs no lookup.
        counting = _CountingSession(db)
        assert await notifier.load_amendment_triage(counting, [_row("vote_recorded", {})]) == {}
        assert counting.text_lookups == 0
    finally:
        await _drop_bill(bill)


@pytest.mark.asyncio
async def test_lookup_failure_degrades_to_untagged(db, monkeypatch):
    """A failing lookup is logged, rolled back to its savepoint, and alerts go out untagged."""
    monkeypatch.setattr(notifier, "_AMENDMENT_TEXTS_SQL", "SELECT * FROM no_such_table_w87c")
    row = _row()
    assert await notifier.load_amendment_triage(db, [row]) == {}
    # The outer transaction is still usable.
    assert (await db.execute(sql("SELECT 1"))).scalar() == 1


@pytest.mark.asyncio
async def test_immediate_email_end_to_end_with_plan_gates(db, monkeypatch, plans, free_solo):  # noqa: F811
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    pro, pro2, free = (f"tri_{k}_{run}" for k in ("pro", "pro2", "free"))
    plans.update({pro: "pro", pro2: "pro"})
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill, bill_number = await _seed_bill_with_amendments(
            conn,
            {("H", "1"): (SUBSTANTIVE, "ok"), ("H", "2"): None},
        )
        u_pro = await _create_user(conn, pro, email_enabled=True)
        u_pro2 = await _create_user(conn, pro2, email_enabled=True)
        u_free = await _create_user(conn, free, email_enabled=True)
        e_pro = await _amendment_event(conn, bill, "1", user_id=u_pro)
        e_untagged = await _amendment_event(conn, bill, "2", user_id=u_pro2)
        e_free = await _amendment_event(conn, bill, "1", user_id=u_free)
    finally:
        await conn.close()

    counting = _CountingSession(db)
    try:
        await notifier.dispatch_pending_alerts(counting)

        sent = dict(zip(sends["to"], zip(sends["subjects"], sends["bodies"], strict=True), strict=True))
        # Pro: tagged subject and the summary in the plain-text body.
        subject, body = sent[f"{pro}@example.com"]
        assert subject.startswith(f"{bill_number}: [Substantive] Amendment 1 filed")
        assert "Substantive: negation or mandate flip." in body
        for dash in DASHES:
            assert dash not in subject and dash not in body
        # No extracted text: delivered, untagged.
        subject2, body2 = sent[f"{pro2}@example.com"]
        assert subject2.startswith(f"{bill_number}: Amendment 2 filed")
        assert not any(tag in subject2 + body2 for tag in TAGS)
        # W78B: the Free account's alert is retired, never sent.
        assert f"{free}@example.com" not in sent
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            stamped = {
                r["id"]: r["d"]
                for r in await conn.fetch(
                    "SELECT id, dispatched_at IS NOT NULL AS d FROM alert_events WHERE id = ANY($1::uuid[])",
                    [e_pro, e_untagged, e_free],
                )
            }
        finally:
            await conn.close()
        assert stamped == {e_pro: True, e_untagged: True, e_free: True}
        # One lookup per drain pass (immediate, then cadence), never one per event.
        assert 1 <= counting.text_lookups <= 2
    finally:
        await _drop_bill(bill)


AMEND_SMS = {"amendments": {"sms": {"cadence": "immediate", "locked": True}}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_router_sms_carries_tag_and_free_org_is_suppressed(rdb, plans):  # noqa: F811
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill, bill_number = await _seed_bill_with_amendments(conn, {("H", "1"): (TECHNICAL, "ok")})
    finally:
        await conn.close()
    try:
        _uid, clerk = await _user(phone=_phone())
        paying = await _org_with(clerk, AMEND_SMS)
        plans[paying[4:]] = "enterprise"
        _uid2, clerk2 = await _user(phone=_phone())
        free_org = await _org_with(clerk2, AMEND_SMS)
        plans[free_org[4:]] = "free"
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            e_paid = await _amendment_event(conn, bill, "1", tenant_key=paying)
            e_free = await _amendment_event(conn, bill, "1", tenant_key=free_org)
        finally:
            await conn.close()

        now = datetime.datetime.now(UTC)
        await nr.route_pending_events(rdb, now)
        (free_row,) = await _rows([e_free], "sms")
        assert free_row["status"] == "suppressed" and free_row["last_error"] == "plan_not_entitled"

        ent.clear_entitlements_cache()
        sender = FakeSms()
        out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=61))
        assert out.sent == 1 and len(sender.sent) == 1
        _to, body = sender.sent[0]
        assert body.startswith(f"StateGov: {bill_number}: [Technical] Amendment 1 filed")
        assert len(body) <= nr.SMS_MAX_CHARS
        (paid_row,) = await _rows([e_paid], "sms")
        assert paid_row["status"] == "sent"
    finally:
        await _drop_bill(bill)
