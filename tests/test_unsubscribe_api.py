"""The public unsubscribe + preferences pages.

DB-backed, against a `TestClient` with NO auth overrides, because "works with
no login" is the whole point of the surface and a client that stubs a signed-in
user would prove nothing.

Ground truth is what ends up in `email_suppressions` and `users`, not what the
page says.
"""

import json
import uuid

import asyncpg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.db import get_session
from legtrack_platform.email_subscribers import legacy_to_cadences
from legtrack_platform.email_links import (
    PURPOSE_PREFERENCES,
    PURPOSE_UNSUBSCRIBE,
    sign_email_token,
)
from legtrack_platform.main import app
from tests.conftest import TEST_DB_URL
from tests.conftest import TEST_DB_DSN


@pytest.fixture
def public_client():
    """A client with the DB dep wired and NOTHING else overridden.

    Deliberately does not override `get_or_create_user`: these routes must
    resolve with no Authorization header at all, and leaving the auth dep in
    place is what proves they never touch it.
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


async def _seed_user(email: str, **kw) -> uuid.UUID:
    """`cadences=` is a per-type map. `cadence=` + `event_types=` is the older
    scalar way of describing the same thing, translated exactly as migration
    0044 translates it."""
    cadences = kw.get("cadences")
    if cadences is None:
        cadences = legacy_to_cadences(
            kw.get("cadence", "immediate"), kw.get("event_types")
        )
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO users (id, clerk_user_id, email, email_enabled, "
            "                   email_event_cadences) "
            "VALUES ($1, $2, $3, $4, $5::jsonb)",
            uid,
            f"clerk_{uid.hex[:16]}",
            email,
            kw.get("email_enabled", True),
            json.dumps(cadences),
        )
        return uid
    finally:
        await conn.close()


async def _read_user(uid):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetchrow(
            "SELECT email_enabled, email_event_cadences "
            "FROM users WHERE id = $1",
            uid,
        )
    finally:
        await conn.close()


async def _suppressed(email: str) -> bool:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return (
            await conn.fetchval(
                "SELECT count(*) FROM email_suppressions WHERE lower(email) = $1",
                email.lower(),
            )
        ) > 0
    finally:
        await conn.close()


async def _clear(email: str) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "DELETE FROM email_suppressions WHERE lower(email) = $1", email.lower()
        )
    finally:
        await conn.close()


def _addr(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}@example.com"


def _unsub_token(email: str) -> str:
    return sign_email_token(email, PURPOSE_UNSUBSCRIBE)


def _prefs_token(email: str) -> str:
    return sign_email_token(email, PURPOSE_PREFERENCES)


# ── Unsubscribe ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_unsubscribe_renders_and_changes_nothing(public_client):
    """THE prefetch guard. Corporate mail scanners GET every link in an email;
    if that unsubscribed people, subscribers would vanish silently."""
    email = _addr("prefetch")
    await _seed_user(email)

    r = public_client.get(f"/api/email/unsubscribe?token={_unsub_token(email)}")

    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert email in r.text
    assert await _suppressed(email) is False


@pytest.mark.asyncio
async def test_post_unsubscribe_suppresses_and_mirrors_email_enabled(public_client):
    email = _addr("unsub")
    uid = await _seed_user(email, email_enabled=True)

    r = public_client.post(f"/api/email/unsubscribe?token={_unsub_token(email)}")

    assert r.status_code == 200
    assert await _suppressed(email) is True
    # The mirror: the app's own preferences endpoint reads email_enabled, so it
    # must agree with what actually happens at send time.
    assert (await _read_user(uid))["email_enabled"] is False


@pytest.mark.asyncio
async def test_unsubscribe_pages_grant_no_preferences_access(public_client, monkeypatch):
    """An unsubscribe link may stop mail and nothing more. Neither unsubscribe
    response may sign a preferences token, which would read and change the
    address's settings."""
    from legtrack_platform import email_links

    signed: list[str] = []
    real_sign = email_links.sign_email_token

    def spy(email, purpose, **kw):
        signed.append(purpose)
        return real_sign(email, purpose, **kw)

    email = _addr("unsub-scope")
    await _seed_user(email)
    token = _unsub_token(email)
    monkeypatch.setattr(email_links, "sign_email_token", spy)

    shown = public_client.get(f"/api/email/unsubscribe?token={token}")
    done = public_client.post(f"/api/email/unsubscribe?token={token}")

    assert shown.status_code == 200 and done.status_code == 200
    assert await _suppressed(email) is True
    assert PURPOSE_PREFERENCES not in signed
    for r in (shown, done):
        assert "/api/email/preferences" not in r.text


@pytest.mark.asyncio
async def test_unsubscribe_is_idempotent(public_client):
    """A provider retrying its one-click POST, or a person clicking twice, must
    not error and must not write a second row."""
    email = _addr("idem")
    await _seed_user(email)
    token = _unsub_token(email)

    first = public_client.post(f"/api/email/unsubscribe?token={token}")
    second = public_client.post(f"/api/email/unsubscribe?token={token}")

    assert first.status_code == 200
    assert second.status_code == 200
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        n = await conn.fetchval(
            "SELECT count(*) FROM email_suppressions WHERE lower(email) = $1",
            email.lower(),
        )
    finally:
        await conn.close()
    assert n == 1


@pytest.mark.asyncio
async def test_unsubscribe_works_for_an_address_with_no_account(public_client):
    """A literal tenant `notify_emails` recipient. Today these people have no
    user row and, before this story, no way to leave by any path. This is also
    the shape story 3.5 makes normal."""
    email = _addr("no_account")

    r = public_client.post(f"/api/email/unsubscribe?token={_unsub_token(email)}")

    assert r.status_code == 200
    assert await _suppressed(email) is True


@pytest.mark.asyncio
async def test_forged_token_is_rejected_and_changes_nothing(public_client):
    """A tampered token must not unsubscribe anybody, and must not reveal
    whether the address it names is a subscriber."""
    victim = _addr("victim")
    attacker = _addr("attacker")
    await _seed_user(victim)
    # Attacker's own valid payload, re-pointed at the victim's address.
    forged = (
        _unsub_token(victim).split(".")[0] + "." + _unsub_token(attacker).split(".")[1]
    )

    get_r = public_client.get(f"/api/email/unsubscribe?token={forged}")
    post_r = public_client.post(f"/api/email/unsubscribe?token={forged}")

    assert get_r.status_code == 400
    assert post_r.status_code == 400
    assert victim not in post_r.text
    assert await _suppressed(victim) is False


@pytest.mark.asyncio
async def test_missing_and_junk_tokens_are_rejected(public_client):
    assert public_client.get("/api/email/unsubscribe").status_code == 400
    assert public_client.post("/api/email/unsubscribe?token=nonsense").status_code == 400
    assert public_client.get("/api/email/preferences?token=").status_code == 400


@pytest.mark.asyncio
async def test_the_pages_need_no_authorization_header(public_client):
    """Stated as its own test because it is the requirement, not a side effect:
    a recipient who will never have an account has to be able to open these."""
    email = _addr("noauth")
    await _seed_user(email)
    r = public_client.get(f"/api/email/preferences?token={_prefs_token(email)}")
    assert r.status_code == 200
    assert "Authorization" not in r.request.headers


# ── Preferences ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_prefs_page_shows_current_settings_for_an_account(public_client):
    """Account holders get the same six-row loudness control subscribers do,
    because both now store one cadence per event type."""
    email = _addr("prefs")
    await _seed_user(
        email,
        cadences={
            # "A bill actually moves" — weekly.
            "status_changed": "weekly",
            "vote_recorded": "weekly",
            "recommended_for_study": "weekly",
            # "A hearing gets scheduled or moves" — right away. Everything
            # else is absent, which reads as off.
            "hearing_scheduled": "immediate",
        },
    )

    r = public_client.get(f"/api/email/preferences?token={_prefs_token(email)}")

    assert r.status_code == 200
    assert email in r.text
    # Each row carries its OWN cadence, which is the whole point of the story.
    assert 'name="row_bill_moves" value="weekly" checked' in r.text
    assert 'name="row_hearings" value="immediate" checked' in r.text
    # A row nobody chose reads as off, and shows as off.
    assert 'name="row_documents" value="off" checked' in r.text
    # Plain English, never the engine's identifiers.
    assert "A bill actually moves" in r.text
    assert "status_changed" not in r.text


@pytest.mark.asyncio
async def test_prefs_page_round_trips_a_per_type_cadence_change(public_client):
    """The acceptance case: set a DIFFERENT cadence per row with no login, and
    both stick. One roundup for bill movement, a heads-up the moment a hearing
    moves — the thing a scalar cadence could not express."""
    email = _addr("cadence")
    uid = await _seed_user(email, cadence="immediate")
    token = _prefs_token(email)

    r = public_client.post(
        f"/api/email/preferences?token={token}",
        data={
            "action": "save",
            "row_bill_moves": "daily",
            "row_hearings": "immediate",
            "row_agendas": "off",
            "row_documents": "off",
            "row_amendments": "off",
            "row_topics": "off",
        },
    )

    assert r.status_code == 200
    row = await _read_user(uid)
    assert json.loads(row["email_event_cadences"]) == {
        "status_changed": "daily",
        "important_action": "daily",
        "vote_recorded": "daily",
        "recommended_for_study": "daily",
        "hearing_scheduled": "immediate",
    }
    # Re-rendered from the database, not echoed from the request.
    assert 'name="row_bill_moves" value="daily" checked' in r.text
    assert 'name="row_hearings" value="immediate" checked' in r.text


@pytest.mark.asyncio
async def test_prefs_save_rejects_an_unknown_value_and_writes_nothing(public_client):
    """Same validation rules as PATCH /api/me/preferences. A bad value is a
    refusal, never a silently dropped field."""
    email = _addr("badvalue")
    uid = await _seed_user(email, cadence="immediate")
    token = _prefs_token(email)
    before = json.loads((await _read_user(uid))["email_event_cadences"])

    bad_cadence = public_client.post(
        f"/api/email/preferences?token={token}",
        data={"action": "save", "row_bill_moves": "hourly"},
    )

    assert bad_cadence.status_code == 400
    # Not partially applied: the other five rows in that same POST are
    # untouched too, because validation runs before anything is written.
    assert json.loads((await _read_user(uid))["email_event_cadences"]) == before


@pytest.mark.asyncio
async def test_prefs_page_for_an_address_with_no_account_offers_only_unsubscribe(
    public_client,
):
    """Trust rule: show only what we can read. No invented user, no invented
    tenant name, and no cadence control we could not save."""
    email = _addr("literal")

    r = public_client.get(f"/api/email/preferences?token={_prefs_token(email)}")

    assert r.status_code == 200
    assert "Unsubscribe me" in r.text
    assert "value=\"weekly\"" not in r.text
    assert "organization" in r.text


@pytest.mark.asyncio
async def test_prefs_save_for_an_address_with_no_account_is_refused(public_client):
    """It must not invent a user row to hang preferences on. That is story 3.5,
    and doing it here would fabricate an account nobody asked for."""
    email = _addr("literal_save")

    r = public_client.post(
        f"/api/email/preferences?token={_prefs_token(email)}",
        data={"action": "save", "cadence": "daily"},
    )

    assert r.status_code == 400
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        n = await conn.fetchval(
            "SELECT count(*) FROM users WHERE lower(email) = $1", email.lower()
        )
    finally:
        await conn.close()
    assert n == 0


@pytest.mark.asyncio
async def test_unsubscribe_then_resubscribe_from_the_prefs_page(public_client):
    """Re-subscribe is a first-class action, not a support ticket."""
    email = _addr("resub")
    uid = await _seed_user(email, email_enabled=True)
    token = _prefs_token(email)

    public_client.post(
        f"/api/email/preferences?token={token}", data={"action": "unsubscribe"}
    )
    assert await _suppressed(email) is True
    assert (await _read_user(uid))["email_enabled"] is False

    r = public_client.post(
        f"/api/email/preferences?token={token}", data={"action": "resubscribe"}
    )

    assert r.status_code == 200
    assert await _suppressed(email) is False
    assert (await _read_user(uid))["email_enabled"] is True


@pytest.mark.asyncio
async def test_a_suppressed_address_sees_the_resubscribe_page_not_the_form(
    public_client,
):
    email = _addr("suppressed_view")
    await _seed_user(email)
    public_client.post(f"/api/email/unsubscribe?token={_unsub_token(email)}")

    r = public_client.get(f"/api/email/preferences?token={_prefs_token(email)}")

    assert r.status_code == 200
    assert "Turn alerts back on" in r.text
    assert 'name="cadence"' not in r.text
    await _clear(email)


# ── Parser boundary (CVE-2026-54283 / CVE-2026-53539) ─────────────────────
# The preferences POST is reachable with no account, so a bad token must be
# turned away before the form parser runs, and an oversize body before
# anything reads it.


@pytest.mark.asyncio
async def test_prefs_save_with_a_bad_token_never_parses_the_form(public_client, monkeypatch):
    from starlette.requests import Request

    calls = []
    real_form = Request.form

    def spy(self, *args, **kwargs):
        calls.append(self.url.path)
        return real_form(self, *args, **kwargs)

    monkeypatch.setattr(Request, "form", spy)

    r = public_client.post(
        "/api/email/preferences?token=nonsense", data={"action": "unsubscribe"}
    )

    assert r.status_code == 400
    assert calls == []


@pytest.mark.asyncio
async def test_prefs_save_refuses_an_oversize_body_before_reading_it(public_client):
    email = _addr("oversize")
    await _seed_user(email)
    token = _prefs_token(email)

    r = public_client.post(
        f"/api/email/preferences?token={token}",
        data={"action": "unsubscribe", "topic_terms": "x" * (70 * 1024)},
    )

    assert r.status_code == 413
    assert await _suppressed(email) is False


@pytest.mark.asyncio
async def test_signup_refuses_an_oversize_body(public_client):
    r = public_client.post(
        "/api/email/subscribers",
        data={"email": _addr("big"), "topic_terms": "y" * (70 * 1024)},
    )
    assert r.status_code == 413


@pytest.mark.asyncio
async def test_prefs_save_accepts_multipart_as_well_as_urlencoded(public_client):
    email = _addr("multipart")
    await _seed_user(email, email_enabled=True)
    token = _prefs_token(email)

    r = public_client.post(
        f"/api/email/preferences?token={token}",
        files={"action": (None, "unsubscribe")},
    )

    assert r.status_code == 200
    assert "multipart/form-data" in r.request.headers["content-type"]
    assert await _suppressed(email) is True


@pytest.mark.asyncio
async def test_prefs_save_refuses_a_file_upload(public_client):
    email = _addr("upload")
    await _seed_user(email)
    token = _prefs_token(email)

    r = public_client.post(
        f"/api/email/preferences?token={token}",
        data={"action": "unsubscribe"},
        files={"attachment": ("a.txt", b"hello", "text/plain")},
    )

    assert r.status_code == 400
    assert await _suppressed(email) is False


@pytest.fixture
def rotation_window(monkeypatch):
    """EMAIL_LINK_SECRET was rotated; the previous secret is in its window."""
    from legtrack_platform.config import get_settings

    monkeypatch.setenv("EMAIL_LINK_SECRET_PREVIOUS", "pre-rotation-secret")
    monkeypatch.setenv("EMAIL_LINK_SECRET_PREVIOUS_UNTIL", "2099-12-31")
    get_settings.cache_clear()
    yield "pre-rotation-secret"
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_old_key_unsubscribe_works_inside_the_window(
    public_client, rotation_window
):
    """A token signed with the pre-rotation secret may still unsubscribe, and
    the pages it reaches carry no preferences link."""
    email = _addr("rotated")
    await _seed_user(email, email_enabled=True)
    old = sign_email_token(email, PURPOSE_UNSUBSCRIBE, secret=rotation_window)

    page = public_client.get(f"/api/email/unsubscribe?token={old}")
    assert page.status_code == 200
    assert email in page.text
    assert "/api/email/preferences" not in page.text

    done = public_client.post(f"/api/email/unsubscribe?token={old}")
    assert done.status_code == 200
    assert await _suppressed(email) is True
    assert "/api/email/preferences" not in done.text
