"""A list's revision must describe the exact snapshot used for conditional edits."""

import asyncio
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform.api.follows import _read_follows
from legtrack_platform.models import TenantWatchGroup, TenantWatchGroupAlerts
from tests.test_guided_lists import draft, read
from tests.test_guided_lists import guided as guided
from tests.test_list_alerts import _seed_bill
from tests.test_list_alerts import as_org as as_org

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("scope", ["user", "org"])
@pytest.mark.parametrize("change", ["remove", "alerts"])
async def test_concurrent_edit_cannot_lend_its_revision_to_old_items(guided, monkeypatch, scope, change):
    client, who, _ = guided
    _, bill = await _seed_bill("Concurrent edit")
    gid = ("priv-start-" if scope == "user" else "my-start-") + uuid.uuid4().hex
    base = f"/api/follows/groups/{gid}"
    url = f"{base}?scope={scope}"
    body = draft(who, gid, bill)
    assert client.put(f"{base}/guided?scope={scope}", json=body).status_code == 200
    before = read(client, gid, scope)
    assert [item["bill"] for item in before["items"]] == [bill]
    assert before["alerts"]["mode"] == "off"

    # Commit from another connection after the reader fetches subscriptions
    # but before it can run another statement. No sleeps or timing guesses.
    execute = AsyncSession.execute
    changed = False

    async def interleave(self, statement, *args, **kwargs):
        nonlocal changed
        result = await execute(self, statement, *args, **kwargs)
        if not changed and "FROM tenant_watch_subscriptions s" in str(statement):
            changed = True
            if change == "remove":
                path = url
                payload = {**draft(who, gid), "label": "Changed elsewhere", "goals": ["Funding"]}
            else:
                path = f"{base}/alerts?scope={scope}"
                payload = {"mode": "stages", "stages": ["final"]}
            response = await asyncio.to_thread(client.put, path, json=payload)
            assert response.status_code == 200, response.text
        return result

    monkeypatch.setattr(AsyncSession, "execute", interleave)
    snapshot = read(client, gid, scope)
    assert changed and snapshot == before
    current = read(client, gid, scope)
    assert current["updated_at"] != snapshot["updated_at"]
    if change == "remove":
        assert current["items"] == [] and current["goals"] == ["Funding"]
        assert current["app_state"]["list"]["bills"] == []
    else:
        assert current["alerts"]["stages"] == ["final"]

    stale = {**body, "expected_updated_at": snapshot["updated_at"], "replacement_alerts": {"mode": "off"}}
    assert client.put(url, json=stale).status_code == 409
    assert read(client, gid, scope) == current


async def test_service_read_does_not_mix_cached_orm_objects_with_new_subscriptions(guided, db):
    client, who, _ = guided
    _, bill = await _seed_bill("Service read")
    gid = "priv-start-" + uuid.uuid4().hex
    owner = "user:" + who["sub"]
    base = f"/api/follows/groups/{gid}"
    assert client.put(f"{base}/guided?scope=user", json=draft(who, gid, bill)).status_code == 200
    # Keep both objects alive in this session's identity map across the edit.
    group = await db.get(TenantWatchGroup, (owner, gid))
    alerts = await db.get(TenantWatchGroupAlerts, (owner, gid))
    assert group.label == "Schools" and alerts.mode == "off"
    payload = {
        **draft(who, gid),
        "label": "Funding",
        "expected_updated_at": group.updated_at.isoformat(),
        "replacement_alerts": {"mode": "stages", "stages": ["final"]},
    }
    response = client.put(f"{base}?scope=user", json=payload)
    assert response.status_code == 200, response.text
    snapshot = await _read_follows(db, owner)
    saved = next(g for g in snapshot.groups if g.id == gid)
    assert saved.items == [] and saved.label == "Funding"
    assert saved.alerts.stages == ["final"]
    assert saved.updated_at != group.updated_at
    assert saved.model_dump(mode="json") == read(client, gid, "user")
