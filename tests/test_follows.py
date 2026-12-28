"""Core follows: the D22 write path (api/follows.py), account purge, Clerk
webhooks, and the legacy PUT freeze after carry-over."""

import base64
import datetime
import hashlib
import hmac
import json
import time
import types
import uuid

import asyncpg
import pytest

from legtrack_platform import account_purge
from legtrack_platform.api import clerk_webhooks, follows, tenant_changes, tenant_watch
from legtrack_platform.auth import active_org_id, get_clerk_claims
from legtrack_platform.main import app
from tests.conftest import TEST_DB_DSN


def _run() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
def as_caller(endpoint_client, monkeypatch):
    """Sign requests in as a given Clerk user (and optional active org)."""
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    async def _no_members(_org):
        return None

    monkeypatch.setattr(follows, "clerk_org_member_ids", _no_members)
    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, org: str | None = None):
        who.clear()
        who["sub"] = sub
        if org:
            who["org_id"] = org
            # Real session tokens carry the member's role with the org.
            who["org_role"] = "org:admin"
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


async def _seed(run: str) -> dict:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await conn.fetchval(
            "SELECT id FROM sessions WHERE code='2025R' AND jurisdiction='AR'"
        )
        if sid is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
                "VALUES ($1, '2025R', 2025, 'regular', '2025R', 'AR')",
                sid,
            )
        n = 1_000_000 + int(run, 16) % 900_000_000
        measure = f"SB{n}"
        dead = f"SB{n + 1}"
        bill = uuid.uuid4()
        dead_bill = uuid.uuid4()
        for bid, m, disp in ((bill, measure, "pending"), (dead_bill, dead, "enacted")):
            await conn.execute(
                "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, "
                " title, disposition) VALUES ($1, $2, $3, 'S', 'SB', $4, 'Follow test', $5)",
                bid, sid, m, int(m[2:]), disp,
            )
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1, $2, $3, 'S')",
            cid, sid, f"Follows Committee {run}",
        )
    finally:
        await conn.close()
    return {"measure": measure, "dead": dead, "bill": bill, "dead_bill": dead_bill, "committee": cid}


async def _rows(tenant_key: str) -> list:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(
            "SELECT * FROM tenant_watch_subscriptions WHERE tenant_key=$1 ORDER BY item_type",
            tenant_key,
        )
    finally:
        await conn.close()


async def _fetchval(sql: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetchval(sql, *args)
    finally:
        await conn.close()


def test_active_org_reads_both_token_versions():
    assert active_org_id({"org_id": "org_a"}) == "org_a"
    assert active_org_id({"o": {"id": "org_b"}}) == "org_b"
    assert active_org_id({"sub": "user_x"}) is None


def test_org_scope_needs_active_org(as_caller):
    c = as_caller(f"user_f_{_run()}")
    r = c.put("/api/follows/groups/g1?scope=org", json={"items": []})
    assert r.status_code == 403


@pytest.mark.parametrize("field", ["terms", "exclude_terms"])
def test_overlong_topic_term_is_refused(as_caller, field):
    c = as_caller(f"user_f_{_run()}")
    item = {"type": "topic", "label": "Water", "terms": ["water"], field: ["x" * 301]}
    r = c.put("/api/follows/groups/g1?scope=user", json={"items": [item]})
    assert r.status_code == 422, r.text


def test_clean_terms_keeps_the_first_twenty_distinct():
    raw = ["Water", " water ", "", *(f"t{i}" for i in range(50))]
    assert follows._clean_terms(raw) == ["water", *(f"t{i}" for i in range(19))]


@pytest.mark.asyncio
async def test_org_group_write_read_and_replace(as_caller):
    run = _run()
    seed = await _seed(run)
    user, org = f"user_f_{run}", f"org_f_{run}"
    c = as_caller(user, org)
    items = [
        {"type": "bill", "bill": seed["measure"], "label": seed["measure"]},
        {"type": "bill", "bill": seed["dead"], "label": seed["dead"]},
        {"type": "committee", "committee_id": str(seed["committee"]), "label": "Cmte"},
        {"type": "topic", "label": "Broadband", "terms": ["broadband", "fiber"]},
        {"type": "legislator", "legislator": "jane-doe", "label": "Sen. Doe"},
        {"type": "bill", "bill": "HB999999999"},
    ]
    r = c.put("/api/follows/groups/client-1?scope=org", json={"label": "Client One", "items": items})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accepted"] == 5
    assert body["unresolved"] == ["bill/HB999999999"]

    rows = await _rows(f"org:{org}")
    assert len(rows) == 5
    assert {r["watchlist_label"] for r in rows} == {"Client One"}
    assert {r["item_type"] for r in rows} == {"bill", "committee", "topic", "legislator"}
    first_created = {r["id"]: r["created_at"] for r in rows}

    # The writer is on the firm's notify list and has an account row.
    ids = await _fetchval(
        "SELECT notify_clerk_user_ids FROM tenant_watch_settings WHERE tenant_key=$1",
        f"org:{org}",
    )
    assert json.loads(ids) == [user]
    assert await _fetchval("SELECT count(*) FROM users WHERE clerk_user_id=$1", user) == 1

    # The enacted bill got its baseline, so following it replays nothing.
    assert await _fetchval(
        "SELECT count(*) FROM alert_events WHERE tenant_key=$1 AND bill_id=$2 "
        "AND event_type='status_changed' AND dispatched_at IS NOT NULL",
        f"org:{org}", seed["dead_bill"],
    ) == 1

    # Re-save without the dead bill; the topic comes back by label only.
    items2 = [i for i in items if i.get("bill") != seed["dead"]]
    items2[2] = {"type": "topic", "label": "Broadband"}
    r = c.put("/api/follows/groups/client-1?scope=org", json={"label": "Client One", "items": items2})
    assert r.json()["removed"] == 1
    rows = await _rows(f"org:{org}")
    assert len(rows) == 4
    for row in rows:
        assert first_created[row["id"]] == row["created_at"]
    topic = next(r for r in rows if r["item_type"] == "topic")
    assert json.loads(topic["topic_terms"]) == ["broadband", "fiber"]

    got = c.get("/api/follows?scope=org").json()
    assert got["owner"] == f"org:{org}"
    assert [g["id"] for g in got["groups"]] == ["client-1"]
    bills = [i for i in got["groups"][0]["items"] if i["type"] == "bill"]
    assert bills[0]["bill"] == seed["measure"]

    # A personal scope is a different owner and starts empty.
    assert c.get("/api/follows?scope=user").json()["groups"] == []

    r = c.delete("/api/follows/groups/client-1?scope=org")
    assert r.json()["removed"] == 4
    assert await _rows(f"org:{org}") == []


@pytest.mark.asyncio
async def test_user_scope_settings(as_caller):
    run = _run()
    user = f"user_s_{run}"
    c = as_caller(user)
    r = c.patch("/api/follows/settings?scope=user", json={"cadence": "daily", "event_types": ["topic_match"]})
    assert r.status_code == 200, r.text
    assert r.json() == {"cadence": "daily", "event_types": ["topic_match"]}
    assert c.patch("/api/follows/settings?scope=user", json={"event_types": ["nope"]}).status_code == 400
    ids = await _fetchval(
        "SELECT notify_clerk_user_ids FROM tenant_watch_settings WHERE tenant_key=$1",
        f"user:{user}",
    )
    assert json.loads(ids) == [user]


@pytest.mark.asyncio
async def test_org_recipients_trimmed_to_current_members(as_caller, monkeypatch):
    run = _run()
    org = f"org_m_{run}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids) "
            "VALUES ($1, $2::jsonb)",
            f"org:{org}", json.dumps([f"user_left_{run}", f"user_stay_{run}"]),
        )
    finally:
        await conn.close()

    async def _members(_org):
        return {f"user_stay_{run}", f"user_new_{run}"}

    monkeypatch.setattr(follows, "clerk_org_member_ids", _members)
    c = as_caller(f"user_new_{run}", org)
    assert c.put("/api/follows/groups/g?scope=org", json={"items": []}).status_code == 200
    ids = await _fetchval(
        "SELECT notify_clerk_user_ids FROM tenant_watch_settings WHERE tenant_key=$1",
        f"org:{org}",
    )
    assert json.loads(ids) == [f"user_stay_{run}", f"user_new_{run}"]


@pytest.mark.asyncio
async def test_purge_removes_a_deleted_accounts_follows(as_caller, db):
    run = _run()
    seed = await _seed(run)
    user, org = f"user_p_{run}", f"org_p_{run}"
    c = as_caller(user, org)
    c.put("/api/follows/groups/mine?scope=user", json={"items": [{"type": "bill", "bill": seed["measure"]}]})
    c.put("/api/follows/groups/firm?scope=org", json={"items": [{"type": "bill", "bill": seed["measure"]}]})
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for owner in (f"user:{user}", f"org:{org}"):
            await conn.execute(
                "INSERT INTO alert_events (tenant_key, bill_id, event_type) "
                "SELECT $1, bill_id, 'status_changed' FROM tenant_watch_subscriptions "
                "WHERE tenant_key = $1",
                owner,
            )
    finally:
        await conn.close()

    counts = await account_purge.purge_clerk_user(db, user)
    await db.commit()
    assert counts == {"follows": 1, "notify_lists": 1, "accounts": 1}
    assert await _rows(f"user:{user}") == []
    assert await _fetchval("SELECT count(*) FROM alert_events WHERE tenant_key=$1", f"user:{user}") == 0
    assert await _fetchval("SELECT count(*) FROM alert_events WHERE tenant_key=$1", f"org:{org}") == 1
    # The firm keeps its follows; the person is off its list.
    assert len(await _rows(f"org:{org}")) == 1
    ids = await _fetchval(
        "SELECT notify_clerk_user_ids FROM tenant_watch_settings WHERE tenant_key=$1",
        f"org:{org}",
    )
    assert json.loads(ids) == []

    # The firm itself deleted: its follows, settings and events go too.
    assert (await account_purge.purge_clerk_org(db, org))["tenant_watch_subscriptions"] == 1
    await db.commit()
    assert await _rows(f"org:{org}") == []
    assert await _fetchval("SELECT count(*) FROM alert_events WHERE tenant_key=$1", f"org:{org}") == 0


@pytest.mark.asyncio
async def test_sweep_refuses_mass_deletion(db, monkeypatch):
    monkeypatch.setattr(
        account_purge,
        "get_settings",
        lambda: types.SimpleNamespace(
            clerk_secret_key="sk_test", clerk_extra_issuers="", clerk_api_url="http://x"
        ),
    )

    async def _gone(_client, _uid):
        return False

    monkeypatch.setattr(account_purge, "_clerk_has_user", _gone)
    run = _run()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for i in range(3):
            await conn.execute("INSERT INTO users (id, clerk_user_id) VALUES ($1, $2)", uuid.uuid4(), f"user_sw{i}_{run}")
    finally:
        await conn.close()
    out = await account_purge.sweep_deleted_accounts(db, force=True)
    assert out["purged"] == 0 and out["refused"] >= 3
    assert await _fetchval("SELECT count(*) FROM users WHERE clerk_user_id LIKE $1", f"user_sw%_{run}") == 3


def _sign(secret: str, msg_id: str, ts: str, body: bytes) -> str:
    key = base64.b64decode(secret[len("whsec_"):])
    sig = base64.b64encode(
        hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    ).decode()
    return f"v1,{sig}"


@pytest.mark.asyncio
async def test_clerk_webhook_user_deleted(as_caller, monkeypatch):
    secret = "whsec_" + base64.b64encode(b"k" * 24).decode()
    monkeypatch.setattr(
        clerk_webhooks, "get_settings", lambda: types.SimpleNamespace(clerk_webhook_secret=secret)
    )
    run = _run()
    seed = await _seed(run)
    user = f"user_w_{run}"
    c = as_caller(user)
    c.put("/api/follows/groups/mine?scope=user", json={"items": [{"type": "bill", "bill": seed["measure"]}]})

    body = json.dumps({"type": "user.deleted", "data": {"id": user, "deleted": True}}).encode()
    ts = str(int(time.time()))
    bad = c.post(
        "/api/clerk/webhooks",
        content=body,
        headers={"svix-id": "m1", "svix-timestamp": ts, "svix-signature": "v1,AAAA"},
    )
    assert bad.status_code == 401
    ok = c.post(
        "/api/clerk/webhooks",
        content=body,
        headers={"svix-id": "m1", "svix-timestamp": ts, "svix-signature": _sign(secret, "m1", ts, body)},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["follows"] == 1
    assert await _rows(f"user:{user}") == []


def test_clerk_webhook_off_without_secret(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        clerk_webhooks, "get_settings", lambda: types.SimpleNamespace(clerk_webhook_secret="")
    )
    assert endpoint_client.post("/api/clerk/webhooks", content=b"{}").status_code == 503


@pytest.mark.asyncio
async def test_legacy_put_refused_once_superseded(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        tenant_watch, "get_settings", lambda: types.SimpleNamespace(app_sync_token="svc")
    )
    tk = f"legacy-{_run()}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO tenant_watch_settings (tenant_key, superseded_by, superseded_at) "
            "VALUES ($1, 'org:org_z', now())",
            tk,
        )
    finally:
        await conn.close()
    r = endpoint_client.put(
        f"/api/tenants/{tk}/watch-subscriptions",
        json={"items": []},
        headers={"x-stateleg-service-token": "svc"},
    )
    assert r.status_code == 410


@pytest.mark.asyncio
async def test_carry_over_copies_follows_and_supersedes(db):
    from legtrack_platform.follows_carry_over import (
        apply_plan,
        build_plan,
        owner_counts,
        parity,
        user_parity,
    )

    run = _run()
    seed = await _seed(run)
    legacy_tenant = str(uuid.uuid4())
    org = f"org_c_{run}"
    member = f"user_c_{run}"
    wl = uuid.uuid4()
    bill_item, topic_item, leg_item = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, item_type, "
            " jurisdiction, bill_id, created_at) VALUES ($1, $2, $3, 'bill', 'AR', $4, "
            " now() - interval '40 days')",
            bill_item, legacy_tenant, str(wl), seed["dead_bill"],
        )
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, item_type, "
            " jurisdiction, topic_terms) VALUES ($1, $2, $3, 'topic', 'AR', $4::jsonb)",
            topic_item, legacy_tenant, str(wl), json.dumps(["water", "wells"]),
        )
        await conn.execute(
            "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids, notify_cadence) "
            "VALUES ($1, $2::jsonb, 'daily')",
            legacy_tenant, json.dumps([member]),
        )
        core_rows = [dict(r) for r in await conn.fetch(
            "SELECT * FROM tenant_watch_subscriptions WHERE tenant_key=$1", legacy_tenant)]
        core_settings = [dict(r) for r in await conn.fetch(
            "SELECT * FROM tenant_watch_settings WHERE tenant_key=$1", legacy_tenant)]
    finally:
        await conn.close()

    tenants = [{"id": legacy_tenant, "clerk_org_id": org, "clerk_user_id": None}]
    wls = [{"id": wl, "tenant_id": legacy_tenant, "name": "Water client", "archived_at": None}]
    items = [
        {"id": bill_item, "watchlist_id": wl, "item_type": "bill", "jurisdiction": "AR",
         "bill_id": seed["dead"]},
        {"id": topic_item, "watchlist_id": wl, "item_type": "topic", "jurisdiction": "AR",
         "topic_label": "Water"},
        {"id": leg_item, "watchlist_id": wl, "item_type": "legislator", "jurisdiction": "AR",
         "legislator_id": "leg-uuid-1", "legislator_name": "Sen. Doe"},
    ]
    plan = build_plan(tenants, wls, items, core_rows, core_settings)
    assert not plan.unresolved
    await apply_plan(db, plan)
    await db.commit()
    await apply_plan(db, plan)  # idempotent
    await db.commit()

    after = await owner_counts(db, [f"org:{org}"])
    table = parity(plan, after)
    assert table == [
        {
            "owner": f"org:{org}",
            "before": 3,
            "after": 3,
            "duplicates_collapsed": 0,
            "by_type_before": {"bill": 1, "legislator": 1, "topic": 1},
            "by_type_after": {"bill": 1, "legislator": 1, "topic": 1},
            "match": True,
        }
    ]
    assert user_parity(plan, core_settings, after) == [
        {"clerk_user_id": member, "before": 3, "after": 3, "match": True}
    ]

    rows = await _rows(f"org:{org}")
    assert {r["watchlist_label"] for r in rows} == {"Water client"}
    for r in rows:
        assert r["id"] not in (bill_item, topic_item, leg_item)
        # New follows start now: nothing from the last 40 days replays.
        age = datetime.datetime.now(datetime.UTC) - r["created_at"]
        assert age < datetime.timedelta(hours=1)
    topic = next(r for r in rows if r["item_type"] == "topic")
    assert topic["label"] == "Water"
    assert json.loads(topic["topic_terms"]) == ["water", "wells"]

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        legacy = await conn.fetchrow(
            "SELECT superseded_by, superseded_at FROM tenant_watch_settings WHERE tenant_key=$1",
            legacy_tenant,
        )
        new = await conn.fetchrow(
            "SELECT notify_clerk_user_ids, notify_cadence FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            f"org:{org}",
        )
        legacy_left = await conn.fetchval(
            "SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key=$1", legacy_tenant
        )
        baseline = await conn.fetchval(
            "SELECT count(*) FROM alert_events WHERE tenant_key=$1 AND bill_id=$2 "
            "AND event_type='status_changed'",
            f"org:{org}", seed["dead_bill"],
        )
    finally:
        await conn.close()
    assert legacy["superseded_by"] == f"org:{org}" and legacy["superseded_at"] is not None
    assert json.loads(new["notify_clerk_user_ids"]) == [member]
    assert new["notify_cadence"] == "daily"
    assert legacy_left == 2  # legacy rows stay
    assert baseline == 1


@pytest.mark.asyncio
async def test_labels_for_a_carried_tenant(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        tenant_changes, "get_settings", lambda: types.SimpleNamespace(tenant_feed_token="feed")
    )
    run = _run()
    legacy, other = str(uuid.uuid4()), str(uuid.uuid4())
    owner = f"org:org_l{run}"
    mine, theirs = str(uuid.uuid4()), str(uuid.uuid4())
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for tk, by in ((legacy, owner), (other, f"org:org_m_{run}")):
            await conn.execute(
                "INSERT INTO tenant_watch_settings (tenant_key, superseded_by, superseded_at) "
                "VALUES ($1, $2, now())",
                tk, by,
            )
        for tk, wl, label in ((owner, mine, "Water"), (f"org:org_m_{run}", theirs, "Other firm")):
            await conn.execute(
                "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, "
                " watchlist_label, item_type, jurisdiction, topic_terms) "
                "VALUES ($1, $2, $3, $4, 'topic', 'AR', '[\"water\"]'::jsonb)",
                uuid.uuid4(), tk, wl, label,
            )
    finally:
        await conn.close()

    async def role(org, user, *, fresh):
        return "viewer"

    async def cleared(db, claims):
        return claims

    monkeypatch.setattr(tenant_changes.org_roles, "clerk_member_role", role)
    monkeypatch.setattr(tenant_changes, "recheck_restricted_org", cleared)
    svc = {"x-stateleg-feed-token": "feed", "x-stategov-acting-org": owner[4:],
           "x-stategov-acting-user": "user_testmember123"}
    r = endpoint_client.get(
        f"/api/follows/labels?tenant={legacy}&ids={mine},{theirs},nope", headers=svc
    )
    assert r.status_code == 200
    assert r.json() == {mine: "Water"}

    assert endpoint_client.get(
        f"/api/follows/labels?tenant={legacy}&ids={mine}"
    ).status_code == 403
    assert endpoint_client.get(
        f"/api/follows/labels?tenant={legacy}&ids={mine}",
        headers={"x-stateleg-feed-token": "wrong"},
    ).status_code == 403
    # The sync token is not the feed token.
    assert endpoint_client.get(
        f"/api/follows/labels?tenant={legacy}&ids={mine}",
        headers={"x-stateleg-service-token": "feed"},
    ).status_code == 403
    r = endpoint_client.get(
        f"/api/follows/labels?tenant={uuid.uuid4()}&ids={mine}", headers=svc
    )
    assert r.status_code == 403
    assert endpoint_client.get(
        f"/api/follows/labels?tenant={legacy}&ids=", headers=svc
    ).status_code == 400
    assert endpoint_client.get(
        f"/api/follows/labels?tenant=not-a-uuid&ids={mine}", headers=svc
    ).status_code == 422


@pytest.mark.asyncio
async def test_labels_for_an_org_owner(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        tenant_changes, "get_settings", lambda: types.SimpleNamespace(tenant_feed_token="feed")
    )
    run = _run()
    owner, other = f"org:org_o{run}", f"org:org_p{run}"
    mine, theirs = f"cm{run}a", f"cm{run}b"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for tk, wl, label in ((owner, mine, "Serverfarm"), (other, theirs, "Other firm")):
            await conn.execute(
                "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, "
                " watchlist_label, item_type, jurisdiction, topic_terms) "
                "VALUES ($1, $2, $3, $4, 'topic', 'AR', '[\"water\"]'::jsonb)",
                uuid.uuid4(), tk, wl, label,
            )
    finally:
        await conn.close()

    async def role(org, user, *, fresh):
        return "viewer"

    async def cleared(db, claims):
        return claims

    monkeypatch.setattr(tenant_changes.org_roles, "clerk_member_role", role)
    monkeypatch.setattr(tenant_changes, "recheck_restricted_org", cleared)
    svc = {"x-stateleg-feed-token": "feed", "x-stategov-acting-org": owner[4:],
           "x-stategov-acting-user": "user_testmember123"}
    r = endpoint_client.get(f"/api/follows/labels?tenant={owner}&ids={mine},{theirs}", headers=svc)
    assert r.status_code == 200
    assert r.json() == {mine: "Serverfarm"}
    # Only org owners are readable by key; a person's or subscriber's are not.
    assert endpoint_client.get(
        f"/api/follows/labels?tenant=user:user_x&ids={mine}", headers=svc
    ).status_code == 422
    assert endpoint_client.get(
        f"/api/follows/labels?tenant={owner}&ids={mine}"
    ).status_code == 403

