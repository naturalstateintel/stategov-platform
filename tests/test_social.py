"""Legislator social accounts: parsing, store guards, the job, the API.

specs/legacy-feature-port.md section 3. The OpenRouter and Wikidata calls are
mocked; nothing here reaches a real service. Each test makes its own
legislators in a throwaway jurisdiction code so the shared test DB never
mixes them with other suites' rows.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.config import Settings
from legtrack_platform.scripts.social_carryover import map_row
from legtrack_platform.social import store
from legtrack_platform.social.discovery import build_sparql, parse_wikidata, recognize
from legtrack_platform.social.judge import (
    Legislator,
    Verdict,
    decide,
    parse_json_object,
    parse_verdict,
)
from legtrack_platform.workers import social_verify

from .conftest import TEST_DB_URL

# --------------------------------------------------------------------------
# Pure functions
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("https://x.com/RepExample", ("x", "repexample", "https://x.com/repexample")),
        ("twitter.com/@rep_example", ("x", "rep_example", "https://x.com/rep_example")),
        ("https://www.instagram.com/rep.example/", ("instagram", "rep.example", "https://instagram.com/rep.example")),
        ("https://facebook.com/profile.php?id=12345", ("facebook", "12345", "https://facebook.com/profile.php?id=12345")),
        ("https://tiktok.com/@repexample", ("tiktok", "repexample", "https://tiktok.com/@repexample")),
    ],
)
def test_recognize_profiles(raw: str, want: tuple[str, str, str]) -> None:
    h = recognize(raw)
    assert h is not None
    assert (h.platform, h.handle, h.url) == want


@pytest.mark.parametrize(
    "raw",
    [
        "https://x.com/repexample/status/1",  # a post, not a profile
        "https://x.com/search",  # reserved
        "https://x.com/this_handle_is_too_long",  # X handles are 15 chars max
        "https://example.com/repexample",
        "https://tiktok.com/repexample",  # TikTok profiles start with @
        "",
    ],
)
def test_recognize_rejects_non_profiles(raw: str) -> None:
    assert recognize(raw) is None


def test_parse_verdict_is_strict() -> None:
    # Anything but a literal true is not a match.
    v = parse_verdict({"belongs": "likely, but not confirmed", "confidence": 0.9})
    assert v.belongs is False
    assert decide(v) == "rejected"
    v = parse_verdict({"belongs": True, "confidence": True, "accountType": "bogus", "sources": ["ftp://x", 3]})
    assert v.confidence == 0.0
    assert v.account_type == "unknown"
    assert v.sources == []


def _v(belongs: bool = True, conf: float = 0.9, evidence: str = "Bio names the district.",
       sources: list[str] | None = None) -> Verdict:
    return Verdict(belongs, "official", conf, evidence, ["https://example.org/p"] if sources is None else sources)


def test_decide() -> None:
    assert decide(_v()) == "verified"
    assert decide(_v(belongs=False)) == "rejected"
    assert decide(_v(conf=0.69)) == "held"
    assert decide(_v(evidence="")) == "held"
    assert decide(_v(sources=[])) == "held"


def test_parse_json_object_handles_fences_and_prose() -> None:
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('Here it is: {"a": 2} done') == {"a": 2}


def test_wikidata_requires_state_position() -> None:
    q = build_sparql(Legislator("Rep. Pat Example", "H", "12", "R", "AR"), "x")
    assert '"Pat Example"@en' in q
    assert "arkansas" in q
    assert "wdt:P2002" in q
    data = {"results": {"bindings": [{"handle": {"value": "@PatEx"}}, {"handle": {"value": "PatEx"}}]}}
    assert [h.handle for h in parse_wikidata("x", data)] == ["patex"]


def test_carryover_mapping() -> None:
    base = {
        "id": str(uuid.uuid4()),
        "legislator_id": uuid.uuid4(),
        "platform": "x",
        "handle": "h",
        "url": "https://x.com/h",
        "account_type": "official",
        "discovery_source": "wikidata",
        "discovery_confidence": 0.8,
        "verified_at": None,
        "active": True,
        "created_at": None,
    }
    held = map_row({**base, "verification_status": "candidate", "verified_by": None, "verification_evidence": None})
    assert held["status"] == "held"
    assert held["decided_by"] is None
    assert isinstance(held["legislator_id"], str)
    ev = json.dumps({"reason": "bio names district"})
    agent = map_row({**base, "verification_status": "verified", "verified_by": "agent", "verification_evidence": ev})
    assert (agent["status"], agent["decided_by"], json.loads(agent["evidence"])) == (
        "verified", "agent", {"reason": "bio names district"},
    )
    human = map_row({**base, "verification_status": "verified", "verified_by": "human", "verification_evidence": None})
    assert (human["status"], human["decided_by"]) == ("verified", "human")
    with pytest.raises(ValueError):
        map_row({**base, "verification_status": "verified", "verified_by": "agent", "verification_evidence": None})


# --------------------------------------------------------------------------
# DB helpers
# --------------------------------------------------------------------------


def _jur() -> str:
    return "T" + uuid.uuid4().hex[:6].upper()


async def _legislator(db, jur: str, name: str = "Pat Example", chamber: str = "H") -> uuid.UUID:
    lid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, full_name, chamber, district, party)"
            " VALUES (:id, :j, :m, :n, :c, '12', 'R')"
        ),
        {"id": lid, "j": jur, "m": f"SOC-{lid.hex[:12]}", "n": name, "c": chamber},
    )
    await db.commit()
    return lid


async def _status(db, account_id) -> tuple[str, str | None]:
    row = (
        await db.execute(
            text("SELECT status, decided_by FROM legislator_social_accounts WHERE id = :id"),
            {"id": account_id},
        )
    ).first()
    return row[0], row[1]


# --------------------------------------------------------------------------
# Store guards
# --------------------------------------------------------------------------


async def test_verified_needs_evidence_or_human(db) -> None:
    lid = await _legislator(db, _jur())
    with pytest.raises(Exception, match="ck_social_accounts_verified_has_basis"):
        await db.execute(
            text(
                "INSERT INTO legislator_social_accounts (legislator_id, platform, handle, url, discovery_source, status, decided_by)"
                " VALUES (:lid, 'x', 'nobasis', 'https://x.com/nobasis', 'manual', 'verified', 'agent')"
            ),
            {"lid": lid},
        )
    await db.rollback()


async def test_agent_never_overrides_a_human(db) -> None:
    lid = await _legislator(db, _jur())
    assert await store.upsert_candidate(
        db, legislator_id=lid, platform="x", handle="patex", url="https://x.com/patex",
        source="search", confidence=0.5,
    )
    # Same handle, different case: no second row.
    assert not await store.upsert_candidate(
        db, legislator_id=lid, platform="x", handle="PatEx", url="https://x.com/PatEx",
        source="wikidata", confidence=0.8,
    )
    aid = (
        await db.execute(
            text("SELECT id FROM legislator_social_accounts WHERE legislator_id = :lid"), {"lid": lid}
        )
    ).scalar_one()
    await store.record_human_verdict(db, aid, status="rejected", reviewer="op@example.com", note="not them")
    await db.commit()
    assert not await store.record_agent_verdict(
        db, aid, status="verified", account_type="official", evidence={"reason": "x"}
    )
    assert await _status(db, aid) == ("rejected", "human")
    # Re-discovery leaves the human verdict alone.
    assert not await store.upsert_candidate(
        db, legislator_id=lid, platform="x", handle="patex", url="https://x.com/patex",
        source="search", confidence=0.5,
    )
    actors = (
        await db.execute(
            text("SELECT actor FROM legislator_social_reviews WHERE account_id = :a ORDER BY id"), {"a": aid}
        )
    ).scalars().all()
    assert actors == ["discovery:search", "human:op@example.com"]
    await db.commit()


# --------------------------------------------------------------------------
# The job
# --------------------------------------------------------------------------


def _or_reply(content: dict, cost: float = 0.03, searches: int = 1) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": json.dumps(content), "annotations": []}}],
            "usage": {"cost": cost, "server_tool_use_details": {"web_search_requests": searches}},
        },
    )


def _transport(verify_replies: dict[str, dict], search_urls: list[str] | None = None,
               wikidata: list[str] | None = None, calls: list[str] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "query.wikidata.org":
            if calls is not None:
                calls.append("wikidata")
            return httpx.Response(
                200, json={"results": {"bindings": [{"handle": {"value": h}} for h in (wikidata or [])]}}
            )
        assert request.url.host == "openrouter.ai"
        assert request.headers["authorization"] == "Bearer test-social-key"
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"]
        if "THE ACCOUNT TO CHECK" in prompt:
            if calls is not None:
                calls.append("verify")
            for handle, reply in verify_replies.items():
                if f"@{handle})" in prompt:
                    return _or_reply(reply)
            return _or_reply({"belongs": False, "confidence": 0.1, "evidence": "no match"})
        if calls is not None:
            calls.append("search")
        return _or_reply({"urls": search_urls or []}, cost=0.002)

    return httpx.MockTransport(handler)


async def _settings(db, jur: str, **over) -> Settings:
    spent = await store.week_spend(db, social_verify.datetime.now(social_verify.UTC))
    base = {
        "social_enabled": True,
        "openrouter_social_api_key": "test-social-key",
        "social_jurisdictions": [jur],
        "social_platforms": ["x"],
        # Budget relative to whatever earlier tests in this DB already spent.
        "social_weekly_budget_usd": float(spent) + 2.0,
    }
    base.update(over)
    return Settings(**base)


async def test_job_disabled_and_no_key(db) -> None:
    jur = _jur()
    async with httpx.AsyncClient(transport=_transport({})) as client:
        s = await social_verify.run_once(db, await _settings(db, jur, social_enabled=False), client)
        assert s.status == "disabled"
        s = await social_verify.run_once(db, await _settings(db, jur, openrouter_social_api_key=""), client)
        assert s.status == "no_key"
    assert s.cost == 0


async def test_job_finds_checks_and_holds(db) -> None:
    jur = _jur()
    a = await _legislator(db, jur, "Pat Example")
    b = await _legislator(db, jur, "Lee Sample", "S")
    c = await _legislator(db, jur, "Kim Unsure")
    # Wikidata proposes one handle per person; the AI check decides each.
    verdicts = {
        "patex": {"belongs": True, "accountType": "official", "confidence": 0.92,
                  "evidence": "Bio reads State Rep, District 12.", "sources": ["https://example.org/a"]},
        "leesample": {"belongs": False, "confidence": 0.9, "evidence": "A different Lee Sample."},
        "kimunsure": {"belongs": True, "confidence": 0.6, "evidence": "Same name, no office shown.",
                      "sources": ["https://example.org/c"]},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "query.wikidata.org":
            q = request.url.params["query"]
            handle = {"Pat Example": "PatEx", "Lee Sample": "LeeSample", "Kim Unsure": "KimUnsure"}
            for name, h in handle.items():
                if f'"{name}"@en' in q:
                    return httpx.Response(200, json={"results": {"bindings": [{"handle": {"value": h}}]}})
            return httpx.Response(200, json={"results": {"bindings": []}})
        return _transport(verdicts).handle_request(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        s = await social_verify.run_once(db, await _settings(db, jur), client)
    assert (s.status, s.discovered, s.judged, s.verified, s.rejected, s.held) == ("ok", 3, 3, 1, 1, 1)
    # Three checks at $0.03 each (usage.cost includes the web search); no AI
    # search ran because every legislator already had a live candidate.
    assert s.searched == 0
    assert s.cost == Decimal("0.09")
    by_leg = {
        r[0]: (r[1], r[2])
        for r in (
            await db.execute(
                text(
                    "SELECT legislator_id, status, evidence->>'reason' FROM legislator_social_accounts"
                    " WHERE legislator_id = ANY(:ids)"
                ),
                {"ids": [a, b, c]},
            )
        ).all()
    }
    assert by_leg[a] == ("verified", "Bio reads State Rep, District 12.")
    assert by_leg[b][0] == "rejected"
    assert by_leg[c][0] == "held"
    run = (await store.recent_runs(db, 1))[0]
    assert (run["status"], run["verified"], Decimal(run["cost_usd"])) == ("ok", 1, Decimal("0.09"))


async def test_job_ai_search_then_check(db) -> None:
    jur = _jur()
    lid = await _legislator(db, jur, "Pat Example")
    calls: list[str] = []
    t = _transport(
        {"patex": {"belongs": True, "confidence": 0.95, "evidence": "Bio names the district.",
                   "sources": ["https://example.org/a"]}},
        search_urls=["https://x.com/PatEx", "https://x.com/PatEx/status/9", "https://example.com/no"],
        calls=calls,
    )
    async with httpx.AsyncClient(transport=t) as client:
        s = await social_verify.run_once(db, await _settings(db, jur), client)
    assert calls == ["wikidata", "search", "verify"]
    assert (s.searched, s.discovered, s.verified) == (1, 1, 1)
    assert [r["handle"] for r in await store.verified_for_legislator(db, lid)] == ["patex"]
    # Searched recently: the next run does not pay to search again.
    calls.clear()
    async with httpx.AsyncClient(transport=t) as client:
        s = await social_verify.run_once(db, await _settings(db, jur), client)
    assert calls == []
    assert s.cost == 0


async def test_job_stops_cleanly_at_budget(db) -> None:
    jur = _jur()
    for i in range(3):
        await _legislator(db, jur, f"Budget Person {i}")
    calls: list[str] = []
    t = _transport({}, calls=calls)
    spent = await store.week_spend(db, social_verify.datetime.now(social_verify.UTC))
    # Room for one search under the per-call cap, not two.
    budget = float(spent + social_verify.MAX_SEARCH_CALL_USD + Decimal("0.001"))
    async with httpx.AsyncClient(transport=t) as client:
        s = await social_verify.run_once(db, await _settings(db, jur, social_weekly_budget_usd=budget), client)
    assert s.status == "stopped_budget"
    assert calls.count("search") == 1
    assert spent + s.cost <= Decimal(str(budget))
    run = (await store.recent_runs(db, 1))[0]
    assert run["status"] == "stopped_budget"
    assert run["finished_at"] is not None


async def test_failed_check_is_not_a_verdict(db) -> None:
    jur = _jur()
    lid = await _legislator(db, jur)
    await store.upsert_candidate(
        db, legislator_id=lid, platform="x", handle="patex", url="https://x.com/patex",
        source="manual", confidence=0.9,
    )
    await store.record_search(db, lid, "x", "wikidata", 1)
    await store.record_search(db, lid, "x", "search", 1)
    await db.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}],
                                         "usage": {"cost": 0.02}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        s = await social_verify.run_once(db, await _settings(db, jur), client)
    assert (s.judged, s.errors, s.cost) == (1, 1, Decimal("0.02"))
    status = (
        await db.execute(
            text("SELECT status FROM legislator_social_accounts WHERE legislator_id = :l"), {"l": lid}
        )
    ).scalar_one()
    assert status == "candidate"


async def test_a_reply_without_cost_still_counts() -> None:
    from legtrack_platform.social.judge import WEB_SEARCH_USD, _call

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await _call(client, "test-social-key", "m", "p", 10)
    assert res.cost_usd == WEB_SEARCH_USD


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


def _seed(coro_fn):
    async def go():
        engine = create_async_engine(TEST_DB_URL, future=True)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                return await coro_fn(s)
        finally:
            await engine.dispose()

    return asyncio.run(go())


ADMIN = {"X-Admin-Token": "test-admin-token"}


@pytest.fixture
def admin_env(monkeypatch):
    from legtrack_platform.config import get_settings

    monkeypatch.setenv("ADMIN_API_TOKENS_JSON", json.dumps({"test-admin-token": "op@example.com",
                                                            "other-token": "nobody@example.com"}))
    monkeypatch.setenv("ADMIN_EMAILS_CSV", "op@example.com")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_public_read_shows_only_verified(endpoint_client) -> None:
    async def seed(s):
        lid = await _legislator(s, _jur())
        for h, st in (("good", "verified"), ("bad", "rejected"), ("maybe", "held")):
            await s.execute(
                text(
                    "INSERT INTO legislator_social_accounts"
                    " (legislator_id, platform, handle, url, discovery_source, status, decided_by, evidence)"
                    " VALUES (:l, 'x', :h, :u, 'manual', :st, 'agent', '{\"reason\": \"r\"}')"
                ),
                {"l": lid, "h": h, "u": f"https://x.com/{h}", "st": st},
            )
        await s.commit()
        return lid

    lid = _seed(seed)
    r = endpoint_client.get(f"/api/legislators/{lid}/social")
    assert r.status_code == 200
    assert [a["handle"] for a in r.json()["accounts"]] == ["good"]
    assert r.json()["accounts"][0]["verified_by"] == "agent"
    assert endpoint_client.get(f"/api/legislators/{uuid.uuid4()}/social").status_code == 404
    jur = _seed(lambda s: s.scalar(text("SELECT jurisdiction FROM legislators WHERE id = :id"), {"id": lid}))
    seats = endpoint_client.get(f"/api/social/verified?jurisdiction={jur}&platform=x").json()
    assert [(a["handle"], a["chamber"], a["district"]) for a in seats["accounts"]] == [("good", "H", "12")]
    assert endpoint_client.get(f"/api/social/verified?jurisdiction={jur}&platform=instagram").json()["accounts"] == []
    status = endpoint_client.get("/api/social/status").json()
    assert "week_spend_usd" in status


def test_admin_requires_token(endpoint_client, admin_env) -> None:
    assert endpoint_client.get("/api/admin/social/queue").status_code == 401
    assert endpoint_client.get("/api/admin/social/queue", headers={"X-Admin-Token": "nope"}).status_code == 401
    assert endpoint_client.get("/api/admin/social/queue", headers={"X-Admin-Token": "other-token"}).status_code == 403
    assert endpoint_client.get("/api/admin/social/whoami", headers=ADMIN).json() == {"email": "op@example.com"}


def test_admin_verdict_and_manual_add(endpoint_client, admin_env) -> None:
    async def seed(s):
        lid = await _legislator(s, _jur())
        await store.upsert_candidate(
            s, legislator_id=lid, platform="x", handle="held1", url="https://x.com/held1",
            source="search", confidence=0.5,
        )
        await s.execute(text("UPDATE legislator_social_accounts SET status = 'held' WHERE legislator_id = :l"),
                        {"l": lid})
        await s.commit()
        aid = (await s.execute(text("SELECT id FROM legislator_social_accounts WHERE legislator_id = :l"),
                               {"l": lid})).scalar_one()
        return lid, aid

    lid, aid = _seed(seed)
    q = endpoint_client.get("/api/admin/social/queue", headers=ADMIN).json()
    assert any(a["id"] == str(aid) and a["status"] == "held" for a in q["accounts"])

    r = endpoint_client.post(f"/api/admin/social/accounts/{aid}/verdict", headers=ADMIN,
                             json={"action": "verify", "note": "Checked the bio"})
    assert r.status_code == 200
    assert r.json() == {"id": str(aid), "from": "held", "status": "verified"}
    acc = endpoint_client.get(f"/api/legislators/{lid}/social").json()["accounts"]
    assert [(a["handle"], a["verified_by"]) for a in acc] == [("held1", "human")]

    r = endpoint_client.post("/api/admin/social/accounts", headers=ADMIN,
                             json={"legislator_id": str(lid), "url": "https://instagram.com/pat.example"})
    assert r.status_code == 200
    assert r.json()["platform"] == "instagram"
    r = endpoint_client.post("/api/admin/social/accounts", headers=ADMIN,
                             json={"legislator_id": str(lid), "url": "https://instagram.com/Pat.Example"})
    assert r.status_code == 409
    r = endpoint_client.post("/api/admin/social/accounts", headers=ADMIN,
                             json={"legislator_id": str(lid), "url": "https://example.com/pat"})
    assert r.status_code == 422
    r = endpoint_client.post(f"/api/admin/social/accounts/{uuid.uuid4()}/verdict", headers=ADMIN,
                             json={"action": "reject"})
    assert r.status_code == 404
