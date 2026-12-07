"""Unsubscribe, enforced where it counts: at SEND time.

The page in test_unsubscribe_api.py proves a row lands in `email_suppressions`.
This file proves that row actually stops mail, which is the only claim that
matters legally. Ground truth throughout is how many sends were attempted and
to whom, plus which `alert_events` rows ended up stamped.

DB-backed, on the same harness as test_notifier_policy. The Resend call is
stubbed but the RENDERERS are real, because the footer and the headers are the
compliance artifact and a stubbed renderer would assert nothing about them.
"""

import datetime
import json
import types
import uuid

import asyncpg
import pytest

from legtrack_platform.email_links import (
    PURPOSE_UNSUBSCRIBE,
    verify_email_token,
)
from legtrack_platform.workers import notifier
from tests.test_notifier_policy import (
    TEST_DB_DSN,
    _add_event,
    _create_user,
    _seed_bill,
)

SECRET = "test-email-link-secret-do-not-ship"


def _patch_real_renderers(monkeypatch, *, secret: str = SECRET):
    """Stub only the network call. Renderers run for real.

    Returns a dict recording every send: recipient, subject, html, text and the
    headers the Resend payload would carry.
    """
    sends = {"n": 0, "to": [], "html": [], "text": [], "headers": []}

    async def fake_send(*a, **k):
        sends["n"] += 1
        sends["to"].append(a[3])
        sends["html"].append(a[5])
        sends["text"].append(a[6])
        sends["headers"].append(k.get("headers"))
        return True

    async def fake_sleep(_s):
        pass

    monkeypatch.setattr(notifier.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(notifier, "_send_via_resend", fake_send)
    monkeypatch.setattr(
        notifier,
        "get_settings",
        lambda: types.SimpleNamespace(
            resend_api_key="re_test",
            resend_from_email="noreply@stategov.io",
            resend_from_name="StateGov",
            alert_dispatch_floor_hours=48,
            email_link_secret=secret,
            web_base_url="https://app.stategov.io",
        ),
    )
    return sends


async def _suppress(conn, email: str) -> None:
    await conn.execute(
        "INSERT INTO email_suppressions (email, source) VALUES ($1, 'link') "
        "ON CONFLICT (email) DO NOTHING",
        email.lower(),
    )


async def _dispatched(conn, eid) -> bool:
    return await conn.fetchval(
        "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
    )


async def _create_tenant(conn, tenant_key: str, emails: list[str]) -> None:
    await conn.execute(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_emails, notify_cadence) "
        "VALUES ($1, $2::jsonb, 'immediate')",
        tenant_key,
        json.dumps(emails),
    )


async def _add_tenant_event(conn, tenant_key, bill_id, event_type, created_at):
    eid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO alert_events (id, tenant_key, bill_id, event_type, payload, created_at) "
        "VALUES ($1, $2, $3, $4, '{}'::jsonb, $5)",
        eid, tenant_key, bill_id, event_type, created_at,
    )
    return eid


# ── The claim: unsubscribe stops mail ─────────────────────────────────────


@pytest.mark.asyncio
async def test_unsubscribed_user_receives_nothing(db, monkeypatch):
    """THE STORY. A user who unsubscribed gets zero emails, while a subscribed
    user on the identical event still gets theirs. Both halves matter: a gate
    that suppresses everybody would also pass a one-sided test."""
    sends = _patch_real_renderers(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        gone = await _create_user(conn, f"unsub_gone_{run}", email_enabled=True)
        kept = await _create_user(conn, f"unsub_kept_{run}", email_enabled=True)
        await _suppress(conn, f"unsub_gone_{run}@example.com")
        bill = await _seed_bill(conn, f"HB{5100 + int(run, 16) % 60}", status="READ")
        e_gone = await _add_event(conn, gone, bill, "status_changed", now)
        e_kept = await _add_event(conn, kept, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    assert sends["to"] == [f"unsub_kept_{run}@example.com"]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_kept) is True
        # Left undispatched, not silently stamped: it was never sent, and the
        # retirement sweep is what eventually retires it, exactly as with any
        # other row no pass can mail.
        assert await _dispatched(conn, e_gone) is False
    finally:
        await conn.close()
    assert sends["n"] == 1


@pytest.mark.asyncio
async def test_suppression_beats_a_stale_email_enabled_flag(db, monkeypatch):
    """Belt and braces. The unsubscribe route mirrors `email_enabled = false`,
    but the send gate must not DEPEND on that mirror having happened: an
    address on the suppression list is never mailed even if its user row still
    says email is on."""
    sends = _patch_real_renderers(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(conn, f"unsub_stale_{run}", email_enabled=True)
        await _suppress(conn, f"unsub_stale_{run}@example.com")
        # Deliberately NOT mirrored: email_enabled stays true.
        bill = await _seed_bill(conn, f"HB{5200 + int(run, 16) % 60}", status="READ")
        await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    assert sends["n"] == 0


@pytest.mark.asyncio
async def test_suppression_matches_case_insensitively(db, monkeypatch):
    """A user row carrying a mixed-case address must still match a lowercased
    suppression row. Otherwise unsubscribe silently fails for anyone whose mail
    client capitalised their address."""
    sends = _patch_real_renderers(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)
    mixed = f"Unsub_Case_{run}@Example.COM"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"unsub_case_{run}", email_enabled=True, email=mixed
        )
        await _suppress(conn, mixed)
        bill = await _seed_bill(conn, f"HB{5300 + int(run, 16) % 60}", status="READ")
        await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    assert sends["n"] == 0


@pytest.mark.asyncio
async def test_suppressed_literal_tenant_recipient_is_dropped_and_row_retires(
    db, monkeypatch
):
    """The population this table exists for: a literal `notify_emails` address
    with no user row at all. It is dropped, the remaining recipient still gets
    mail, and a row whose recipients are ALL suppressed takes the existing
    zero-recipient retire-and-stamp path rather than lingering forever."""
    sends = _patch_real_renderers(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)
    gone = f"tenant_gone_{run}@firm.com"
    kept = f"tenant_kept_{run}@firm.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _suppress(conn, gone)
        await _create_tenant(conn, f"t_mixed_{run}", [gone, kept])
        await _create_tenant(conn, f"t_allgone_{run}", [gone])
        bill = await _seed_bill(conn, f"HB{5400 + int(run, 16) % 60}", status="READ")
        e_mixed = await _add_tenant_event(
            conn, f"t_mixed_{run}", bill, "status_changed", now
        )
        e_allgone = await _add_tenant_event(
            conn, f"t_allgone_{run}", bill, "status_changed", now
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    assert sends["to"] == [kept]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_mixed) is True
        # Zero resolvable recipients: retired (stamped, no send), the existing
        # behaviour for a fully filtered tenant row. Unchanged by this story.
        assert await _dispatched(conn, e_allgone) is True
    finally:
        await conn.close()


# ── The compliance artifact: footers and headers ──────────────────────────


@pytest.mark.asyncio
async def test_every_send_carries_the_footer_and_the_headers(db, monkeypatch):
    """One real send through pass A, asserted end to end: the unsubscribe link
    is in the HTML body, in the text body, and in the RFC 8058 headers, and the
    token in it verifies back to this recipient and nobody else."""
    sends = _patch_real_renderers(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)
    addr = f"unsub_footer_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(conn, f"unsub_footer_{run}", email_enabled=True)
        bill = await _seed_bill(conn, f"HB{5500 + int(run, 16) % 60}", status="READ")
        await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    assert sends["n"] == 1
    assert "/api/email/unsubscribe?token=" in sends["html"][0]
    assert "/api/email/preferences?token=" in sends["html"][0]
    # The plain-text alternative gets full URLs, not link text.
    assert "/api/email/unsubscribe?token=" in sends["text"][0]
    assert "/api/email/preferences?token=" in sends["text"][0]

    headers = sends["headers"][0]
    assert headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert headers["List-Unsubscribe"].startswith("<")
    assert headers["List-Unsubscribe"].endswith(">")

    token = headers["List-Unsubscribe"].strip("<>").split("token=")[1]
    assert verify_email_token(token, PURPOSE_UNSUBSCRIBE, secret=SECRET) == addr


@pytest.mark.asyncio
async def test_each_tenant_recipient_gets_their_own_link(db, monkeypatch):
    """A fan-out renders per recipient, not once per row. Sharing one body
    across a notify list would hand every member the same signed token and let
    any one of them unsubscribe all the others."""
    sends = _patch_real_renderers(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)
    a = f"fanout_a_{run}@firm.com"
    b = f"fanout_b_{run}@firm.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _create_tenant(conn, f"t_fan_{run}", [a, b])
        bill = await _seed_bill(conn, f"HB{5600 + int(run, 16) % 60}", status="READ")
        await _add_tenant_event(conn, f"t_fan_{run}", bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    assert sorted(sends["to"]) == sorted([a, b])
    tokens = [
        h["List-Unsubscribe"].strip("<>").split("token=")[1] for h in sends["headers"]
    ]
    assert len(set(tokens)) == 2
    resolved = {
        verify_email_token(t, PURPOSE_UNSUBSCRIBE, secret=SECRET) for t in tokens
    }
    assert resolved == {a, b}
    # And each body carries its own recipient's token, not the other's.
    for to, html in zip(sends["to"], sends["html"], strict=True):
        token = html.split("/api/email/unsubscribe?token=")[1].split('"')[0]
        assert verify_email_token(token, PURPOSE_UNSUBSCRIBE, secret=SECRET) == to


@pytest.mark.asyncio
async def test_digest_carries_the_footer_too(db, monkeypatch):
    """The digest renderer is a separate path from the three per-event ones and
    would be the easy one to miss."""
    sends = _patch_real_renderers(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(conn, f"unsub_digest_{run}", email_enabled=True)
        bill = await _seed_bill(conn, f"HB{5700 + int(run, 16) % 60}", status="READ")
        await _add_event(
            conn, uid, bill, "topic_match", now, {"matched_terms": ["broadband"]}
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    assert sends["n"] == 1
    assert "/api/email/unsubscribe?token=" in sends["html"][0]
    assert "/api/email/unsubscribe?token=" in sends["text"][0]
    assert sends["headers"][0]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


# ── The hard gate ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_link_secret_means_no_send_and_nothing_stamped(db, monkeypatch):
    """A misconfigured deploy delays mail rather than shipping a non-compliant
    email. The row stays in the outbox and goes out on the poll after the key
    is set, so the cost of the gate is bounded and recoverable."""
    sends = _patch_real_renderers(monkeypatch, secret="")
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(conn, f"unsub_nokey_{run}", email_enabled=True)
        bill = await _seed_bill(conn, f"HB{5800 + int(run, 16) % 60}", status="READ")
        eid = await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    assert sends["n"] == 0
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is False
    finally:
        await conn.close()

    # And it goes out on the next poll once the key is configured.
    sends = _patch_real_renderers(monkeypatch)
    await notifier.dispatch_pending_alerts(db)
    assert sends["n"] == 1
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is True
    finally:
        await conn.close()
