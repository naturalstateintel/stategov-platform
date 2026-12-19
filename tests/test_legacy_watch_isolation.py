"""The legacy full-set service cannot edit or resurrect a current watch list."""

import asyncio
import types
import uuid

import pytest
from sqlalchemy import text

from legtrack_platform.api import follows, tenant_watch
from legtrack_platform.follows_carry_over import Plan, apply_plan
from tests.test_guided_lists import counts, draft, read
from tests.test_guided_lists import guided as guided
from tests.test_list_alerts import _seed_bill
from tests.test_list_alerts import as_org as as_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def legacy_keys(db):
    # These tests commit weekly settings in separate requests. Even one such
    # row extends the notifier retention horizon for the entire test database.
    keys = set()
    try:
        yield keys
    finally:
        await db.rollback()
        for table in ("tenant_watch_subscriptions", "tenant_watch_settings"):
            await db.execute(
                text(f"DELETE FROM {table} WHERE tenant_key=ANY(:keys)"), {"keys": list(keys)},
            )
        await db.commit()


@pytest.fixture
def bulk(monkeypatch, endpoint_client):
    token = uuid.uuid4().hex
    monkeypatch.setattr(tenant_watch, "get_settings", lambda: types.SimpleNamespace(app_sync_token=token))

    def put(key, *items):
        return endpoint_client.put(
            f"/api/tenants/{key}/watch-subscriptions",
            headers={"x-stateleg-service-token": token},
            json={"items": items, "notify_cadence": "weekly", "notify_clerk_user_ids": []},
        )

    return put


def topic(gid, item_id=None):
    return {
        "id": str(item_id or uuid.uuid4()), "watchlist_id": gid,
        "item_type": "topic", "topic_terms": ["schools"],
    }


@pytest.mark.parametrize("scope", ["user", "org"])
async def test_reserved_owner_before_during_and_after_delete(guided, bulk, scope):
    c, who, _ = guided
    owner = follows.owner_for(who, scope)
    gid = ("priv-start-" if scope == "user" else "my-start-") + uuid.uuid4().hex
    base = f"/api/follows/groups/{gid}"
    url = f"{base}?scope={scope}"
    create = f"{base}/guided?scope={scope}"
    _, bill = await _seed_bill("Private and team full-set isolation")
    body = draft(who, gid, bill)
    assert bulk(owner, topic(gid)).status_code == 403
    assert await counts(who, gid, scope) == [0, 0, 0]
    created, bulk_put = await asyncio.gather(
        asyncio.to_thread(c.put, create, json=body), asyncio.to_thread(bulk, owner)
    )
    assert created.status_code == 200 and bulk_put.status_code == 403
    before = c.get(f"/api/follows?scope={scope}").json()
    assert read(c, gid, scope)["items"][0]["bill"] == bill
    assert bulk(owner).status_code == 403
    assert bulk(owner, topic(gid)).status_code == 403
    assert c.get(f"/api/follows?scope={scope}").json() == before

    removed, replay = await asyncio.gather(
        asyncio.to_thread(c.delete, url, headers={"x-sg-delete-reason": "manual"}),
        asyncio.to_thread(bulk, owner, topic(gid)),
    )
    assert removed.status_code == 200 and replay.status_code == 403
    assert bulk(owner, topic(gid)).status_code == 403
    assert read(c, gid, scope) is None
    assert c.put(create, json=body).status_code == 410
    undo = {**body, "restore_token": removed.json()["restore_token"]}
    assert c.put(create, json=undo).status_code == 200
    assert await counts(who, gid, scope) == [1, 1, 1]


async def test_subscriber_namespace_is_reserved(bulk):
    assert bulk("sub:" + str(uuid.uuid4()), topic("a")).status_code == 403


@pytest.mark.parametrize("legacy_first", [False, True])
async def test_global_item_id_collision_rolls_back_whole_write(guided, bulk, db, legacy_first, legacy_keys):
    c, who, _ = guided
    owner = follows.owner_for(who, "user")
    legacy = str(uuid.uuid4())
    legacy_keys.add(legacy)
    gid = "priv-start-" + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}/guided?scope=user"
    bid, bill = await _seed_bill("Cross-owner item ID")
    body = draft(who, gid, bill)
    item_id = follows.follow_item_id(owner, gid, f"bill|{bid}")
    conflict = topic("legacy", item_id)
    if legacy_first:
        assert bulk(legacy, conflict).status_code == 200
        rejected = c.put(url, json=body)
        assert await counts(who, gid, "user") == [0, 0, 0]
    else:
        assert c.put(url, json=body).status_code == 200
        before = read(c, gid, "user")
        rejected = bulk(legacy, topic("first"), conflict)
        assert read(c, gid, "user") == before
        assert not await db.scalar(
            text("SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key=:tk"), {"tk": legacy},
        )
    assert rejected.status_code == 409 and rejected.json()["detail"] == "subscription_id_conflict"
    row = (await db.execute(
        text("SELECT tenant_key, item_type FROM tenant_watch_subscriptions WHERE id=:id"), {"id": item_id},
    )).one()
    assert tuple(row) == ((legacy, "topic") if legacy_first else (owner, "bill"))


@pytest.mark.parametrize("scope", ["org", "user"])
async def test_carry_over_cannot_replay_after_edit_or_delete(guided, db, scope):
    c, who, _ = guided
    owner = follows.owner_for(who, scope)
    gid = str(uuid.uuid4())
    url = f"/api/follows/groups/{gid}?scope={scope}"
    plan = Plan(follows=[{
        "id": follows.follow_item_id(owner, gid, "topic|schools"),
        "tenant_key": owner, "watchlist_id": gid, "item_type": "topic",
        "jurisdiction": "AR", "topic_terms": ["schools"],
    }])
    await apply_plan(db, plan)
    await db.commit()
    assert read(c, gid, scope)["items"][0]["terms"] == ["schools"]
    assert c.put(url, json={"label": "Revised", "goals": ["Funding"], "items": []}).status_code == 200
    for deleted in (False, True):
        if deleted:
            assert c.delete(url, headers={"x-sg-delete-reason": "manual"}).status_code == 200
        before = read(c, gid, scope)
        assert before is None if deleted else before["items"] == []
        with pytest.raises(ValueError, match="edited or deleted"):
            await apply_plan(db, plan)
        await db.rollback()
        assert read(c, gid, scope) == before


async def test_carry_without_legacy_settings_freezes_source_and_skips_replay(guided, bulk, db):
    c, who, _ = guided
    owner = follows.owner_for(who, "user")
    gid, source = str(uuid.uuid4()), str(uuid.uuid4())
    plan = Plan(supersede={source: owner}, follows=[{
        "id": follows.follow_item_id(owner, gid, "topic|schools"),
        "tenant_key": owner, "watchlist_id": gid, "item_type": "topic",
        "jurisdiction": "AR", "topic_terms": ["schools"],
    }])
    assert await apply_plan(db, plan) == 1
    await db.commit()
    assert bulk(source).status_code == 410
    assert c.put(f"/api/follows/groups/{gid}?scope=user", json={"items": []}).status_code == 200
    assert read(c, gid, "user") is None
    assert await apply_plan(db, plan) == 0
    await db.commit()
    assert read(c, gid, "user") is None
