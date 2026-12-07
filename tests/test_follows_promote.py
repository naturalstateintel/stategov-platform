"""POST /api/follows/groups/{group_id}/promote: a personal list becomes an
organization list in one transaction."""

from __future__ import annotations

import asyncio
import datetime
import json
import threading
import uuid

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform import org_roles
from legtrack_platform.api import follows
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from legtrack_platform.workers.alert_events import emit_version_added_events
from tests.conftest import TEST_DB_DSN, TEST_DB_URL


def _run() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
def as_member(endpoint_client, monkeypatch):
    """Sign requests in as a Clerk user, optionally in an org with a role."""
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    async def _none(*_a):
        return None

    monkeypatch.setattr(follows, "clerk_org_member_ids", _none)
    monkeypatch.setattr(org_roles, "clerk_member_role", _none)
    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, org: str | None = None, role: str = "org:member"):
        who.clear()
        who["sub"] = sub
        if org:
            who["org_id"] = org
            who["org_role"] = role
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


async def _q(sql: str, *args, val: bool = False):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await (conn.fetchval if val else conn.fetch)(sql, *args)
    finally:
        await conn.close()


async def _seed_bills(run: str) -> dict:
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
        pending, enacted = f"HB{n}", f"HB{n + 1}"
        out = {"pending": pending, "enacted": enacted}
        for m, disp in ((pending, "pending"), (enacted, "enacted")):
            bid = uuid.uuid4()
            out[f"{disp}_id"] = bid
            await conn.execute(
                "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, "
                " title, disposition) VALUES ($1, $2, $3, 'H', 'HB', $4, 'Promote test', $5)",
                bid, sid, m, int(m[2:]), disp,
            )
    finally:
        await conn.close()
    return out


def _make_personal_list(c, seed: dict, gid: str = "explore") -> None:
    r = c.put(
        f"/api/follows/groups/{gid}",
        json={
            "label": "Exploratory",
            "items": [
                {"type": "bill", "bill": seed["pending"], "label": seed["pending"]},
                {"type": "bill", "bill": seed["enacted"], "label": seed["enacted"]},
                {"type": "topic", "label": "Broadband", "terms": ["broadband", "fiber"]},
            ],
            "goals": ["Watch rural broadband"],
            "muted_terms": ["satellite"],
            "app_state": {"view": "grid"},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["accepted"] == 3
    r = c.put(f"/api/follows/groups/{gid}/alerts", json={"mode": "stages", "stages": ["hearing"]})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_editor_promotes_a_personal_list(as_member):
    run = _run()
    seed = await _seed_bills(run)
    user, org = f"user_p_{run}", f"org_p_{run}"
    c = as_member(user)
    _make_personal_list(c, seed)

    c = as_member(user, org, "org:member")  # Clerk member = editor
    r = c.post("/api/follows/groups/explore/promote", json={"new_label": "Team Broadband"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scope"] == "org"
    assert body["label"] == "Team Broadband"
    assert body["item_count"] == 3
    assert body["deleted_source"] is False
    gid = body["group_id"]
    assert gid != "explore"

    org_rows = await _q(
        "SELECT * FROM tenant_watch_subscriptions WHERE tenant_key=$1 AND watchlist_id=$2",
        f"org:{org}", gid,
    )
    personal = await _q(
        "SELECT * FROM tenant_watch_subscriptions WHERE tenant_key=$1", f"user:{user}"
    )
    assert len(org_rows) == 3 and len(personal) == 3
    assert {r["watchlist_label"] for r in org_rows} == {"Team Broadband"}
    # Fresh ids keyed to the org owner, never the personal rows' ids.
    assert not {r["id"] for r in org_rows} & {r["id"] for r in personal}
    topic = next(r for r in org_rows if r["item_type"] == "topic")
    assert json.loads(topic["topic_terms"]) == ["broadband", "fiber"]

    # The org reads the list back with its own fields and alert setting.
    got = c.get("/api/follows?scope=org").json()
    g = next(g for g in got["groups"] if g["id"] == gid)
    assert g["label"] == "Team Broadband"
    assert g["goals"] == ["Watch rural broadband"]
    assert g["muted_terms"] == ["satellite"]
    assert g["app_state"] == {"view": "grid"}
    assert g["alerts"]["mode"] == "stages" and g["alerts"]["stages"] == ["hearing"]
    assert len(g["items"]) == 3
    maker = await _q(
        "SELECT created_by FROM tenant_watch_groups WHERE tenant_key=$1 AND watchlist_id=$2",
        f"org:{org}", gid, val=True,
    )
    assert maker == user
    alerts_by = await _q(
        "SELECT updated_by FROM tenant_watch_group_alerts WHERE tenant_key=$1 AND watchlist_id=$2",
        f"org:{org}", gid, val=True,
    )
    assert alerts_by == user

    # Org recipients come from the org settings: just the promoter, not a copy
    # of the personal routing.
    notify = await _q(
        "SELECT notify_clerk_user_ids FROM tenant_watch_settings WHERE tenant_key=$1",
        f"org:{org}", val=True,
    )
    assert json.loads(notify) == [user]

    audit = await _q(
        "SELECT actor_id, actor_role, object_id, detail FROM org_audit_events "
        "WHERE tenant_key=$1 AND action='list.promote'",
        f"org:{org}",
    )
    assert len(audit) == 1
    a = audit[0]
    assert a["actor_id"] == user and a["actor_role"] == "editor" and a["object_id"] == gid
    assert json.loads(a["detail"]) == {
        "source_group_id": "explore",
        "target_group_id": gid,
        "follows": 3,
        "deleted_source": False,
    }

    # Promoting again makes a second, separate org list.
    again = c.post("/api/follows/groups/explore/promote", json={})
    assert again.status_code == 200, again.text
    assert again.json()["group_id"] != gid
    assert again.json()["label"] == "Exploratory"


@pytest.mark.asyncio
async def test_promote_baselines_so_history_does_not_replay(as_member):
    run = _run()
    seed = await _seed_bills(run)
    user, org = f"user_p_{run}", f"org_p_{run}"
    _make_personal_list(as_member(user), seed)
    c = as_member(user, org)
    r = c.post("/api/follows/groups/explore/promote", json={})
    assert r.status_code == 200, r.text
    gid = r.json()["group_id"]

    rows = await _q(
        "SELECT s.id, s.bill_id, s.created_at, "
        "  (SELECT max(created_at) FROM tenant_watch_subscriptions p "
        "    WHERE p.tenant_key=$3 AND p.bill_id=s.bill_id) AS personal_created "
        "FROM tenant_watch_subscriptions s WHERE s.tenant_key=$1 AND s.watchlist_id=$2 "
        "  AND s.item_type='bill'",
        f"org:{org}", gid, f"user:{user}",
    )
    assert len(rows) == 2
    for row in rows:
        # A new watcher_since: the emitters' no-backfill gate starts now.
        assert row["created_at"] >= row["personal_created"]
    enacted_item = next(r["id"] for r in rows if r["bill_id"] == seed["enacted_id"])
    pending_item = next(r["id"] for r in rows if r["bill_id"] == seed["pending_id"])
    baseline = await _q(
        "SELECT payload FROM alert_events WHERE tenant_key=$1 AND subscription_item_id=$2 "
        "AND event_type='status_changed'",
        f"org:{org}", enacted_item,
    )
    assert len(baseline) == 1
    payload = json.loads(baseline[0]["payload"])
    assert payload["baseline"] is True and payload["new_disposition"] == "enacted"
    assert baseline_dispatched(await _q(
        "SELECT dispatched_at FROM alert_events WHERE subscription_item_id=$1", enacted_item
    ))
    none_for_pending = await _q(
        "SELECT count(*) FROM alert_events WHERE subscription_item_id=$1", pending_item, val=True
    )
    assert none_for_pending == 0


def baseline_dispatched(rows) -> bool:
    return bool(rows) and all(r["dispatched_at"] is not None for r in rows)


@pytest.mark.asyncio
async def test_promote_with_delete_source(as_member):
    run = _run()
    seed = await _seed_bills(run)
    user, org = f"user_p_{run}", f"org_p_{run}"
    _make_personal_list(as_member(user), seed)
    c = as_member(user, org)
    r = c.post("/api/follows/groups/explore/promote", json={"delete_source": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted_source"] is True and body["item_count"] == 3
    for table in ("tenant_watch_subscriptions", "tenant_watch_groups", "tenant_watch_group_alerts"):
        left = await _q(f"SELECT count(*) FROM {table} WHERE tenant_key=$1", f"user:{user}", val=True)
        assert left == 0, table
    org_items = await _q(
        "SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key=$1 AND watchlist_id=$2",
        f"org:{org}", body["group_id"], val=True,
    )
    assert org_items == 3
    detail = await _q(
        "SELECT detail FROM org_audit_events WHERE tenant_key=$1 AND action='list.promote'",
        f"org:{org}", val=True,
    )
    assert json.loads(detail)["deleted_source"] is True
    # The source is gone, so a second promote finds nothing.
    assert c.post("/api/follows/groups/explore/promote", json={}).status_code == 404


@pytest.mark.asyncio
async def test_viewer_cannot_promote(as_member):
    run = _run()
    seed = await _seed_bills(run)
    user, org = f"user_p_{run}", f"org_p_{run}"
    _make_personal_list(as_member(user), seed)
    c = as_member(user, org, "org:viewer")
    r = c.post("/api/follows/groups/explore/promote", json={"delete_source": True})
    assert r.status_code == 403
    assert await _q(
        "SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key=$1", f"org:{org}", val=True
    ) == 0
    assert await _q(
        "SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key=$1", f"user:{user}", val=True
    ) == 3


@pytest.mark.asyncio
async def test_promote_needs_an_active_org(as_member):
    run = _run()
    seed = await _seed_bills(run)
    user = f"user_p_{run}"
    c = as_member(user)
    _make_personal_list(c, seed)
    r = c.post("/api/follows/groups/explore/promote", json={})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_cannot_promote_someone_elses_list(as_member):
    run = _run()
    seed = await _seed_bills(run)
    owner, other, org = f"user_p_{run}", f"user_q_{run}", f"org_p_{run}"
    _make_personal_list(as_member(owner), seed)
    c = as_member(other, org)
    r = c.post("/api/follows/groups/explore/promote", json={"delete_source": True})
    assert r.status_code == 404
    assert await _q(
        "SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key=$1", f"user:{owner}", val=True
    ) == 3
    assert await _q(
        "SELECT count(*) FROM org_audit_events WHERE tenant_key=$1", f"org:{org}", val=True
    ) == 0


def test_promote_rejects_a_bad_group_id(as_member):
    c = as_member(f"user_p_{_run()}", f"org_p_{_run()}")
    assert c.post("/api/follows/groups/bad%20id/promote", json={}).status_code == 400


async def _add_versions(bill_id: uuid.UUID, *filed: datetime.date | None) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for i, d in enumerate(filed):
            await conn.execute(
                "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, pdf_url, filed_date)"
                " VALUES ($1, $2, $3, $4, 'https://example.com/v.pdf', $5)",
                uuid.uuid4(), bill_id, uuid.uuid4().int % 9_000_000_000, f"V{i}", d,
            )
    finally:
        await conn.close()


async def _run_version_emitter() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            await emit_version_added_events(s)
            await s.commit()
    finally:
        await engine.dispose()


async def _org_version_alerts(org: str) -> tuple[int, int]:
    rows = await _q(
        "SELECT payload ? 'baseline' AS baseline FROM alert_events"
        " WHERE tenant_key=$1 AND event_type='version_added'",
        f"org:{org}",
    )
    live = sum(1 for r in rows if not r["baseline"])
    return live, len(rows) - live


@pytest.mark.asyncio
async def test_promote_does_not_replay_undated_or_todays_versions(as_member):
    """Texts already on file, undated or filed today, are not news to the org."""
    run = _run()
    seed = await _seed_bills(run)
    today = datetime.datetime.now(datetime.UTC).date()
    await _add_versions(seed["pending_id"], None, today)
    await _add_versions(seed["enacted_id"], today)
    user, org = f"user_p_{run}", f"org_p_{run}"
    _make_personal_list(as_member(user), seed)
    r = as_member(user, org).post("/api/follows/groups/explore/promote", json={})
    assert r.status_code == 200, r.text

    await _run_version_emitter()
    assert await _org_version_alerts(org) == (0, 3)

    # A text that lands after the promote still alerts the org list.
    await _add_versions(seed["pending_id"], today)
    await _run_version_emitter()
    assert await _org_version_alerts(org) == (1, 3)


async def _seed_org_groups(org: str, n: int) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.executemany(
            "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label) VALUES ($1, $2, $3)",
            [(f"org:{org}", f"seed-{i}", f"Seed {i}") for i in range(n)],
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_promote_refuses_past_the_group_cap(as_member):
    run = _run()
    seed = await _seed_bills(run)
    user, org = f"user_p_{run}", f"org_p_{run}"
    _make_personal_list(as_member(user), seed)
    await _seed_org_groups(org, follows.MAX_GROUPS_PER_OWNER)
    r = as_member(user, org).post("/api/follows/groups/explore/promote", json={})
    assert r.status_code == 413, r.text
    assert await _q(
        "SELECT count(*) FROM tenant_watch_groups WHERE tenant_key=$1", f"org:{org}", val=True
    ) == follows.MAX_GROUPS_PER_OWNER


@pytest.mark.asyncio
async def test_promote_waits_on_the_org_group_lock(as_member):
    """At 199 lists, a promote that races another write sees its group."""
    run = _run()
    seed = await _seed_bills(run)
    user, org = f"user_p_{run}", f"org_p_{run}"
    _make_personal_list(as_member(user), seed)
    await _seed_org_groups(org, follows.MAX_GROUPS_PER_OWNER - 1)
    c = as_member(user, org)

    # Another writer holds the org's group lock and is adding list 200.
    held = await asyncpg.connect(TEST_DB_DSN)
    tx = held.transaction()
    await tx.start()
    await held.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"watch_groups:org:{org}")
    await held.execute(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id) VALUES ($1, 'racer')",
        f"org:{org}",
    )
    out: dict = {}
    t = threading.Thread(
        target=lambda: out.setdefault("r", c.post("/api/follows/groups/explore/promote", json={}))
    )
    t.start()
    try:
        await asyncio.sleep(1.0)
        assert t.is_alive(), "promote did not wait for the org group lock"
    finally:
        await tx.commit()
        await held.close()
    await asyncio.to_thread(t.join, 30)
    assert out["r"].status_code == 413, out["r"].text
    assert await _q(
        "SELECT count(*) FROM tenant_watch_groups WHERE tenant_key=$1", f"org:{org}", val=True
    ) == follows.MAX_GROUPS_PER_OWNER
