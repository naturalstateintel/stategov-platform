"""A staged list recovery must invalidate edits based on the previous stage."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from tests.test_data_loss_guardrails import restore_from_archive
from tests.test_guided_lists import draft, read
from tests.test_guided_lists import guided as guided
from tests.test_list_alerts import _seed_bill
from tests.test_list_alerts import as_org as as_org

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("scope", ["org", "user"])
@pytest.mark.parametrize("table", ["tenant_watch_subscriptions", "tenant_watch_group_alerts"])
async def test_partial_restore_invalidates_stale_edits(guided, db, scope, table):
    client, who, _ = guided
    tenant = "org:" + who["org_id"] if scope == "org" else "user:" + who["sub"]
    gid = ("priv-start-" if scope == "user" else "my-start-") + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}?scope={scope}"
    _, bill = await _seed_bill("Recovered bill")
    _, replacement = await _seed_bill("Stale draft bill")
    body = draft(who, gid, bill)
    assert client.put(url.replace("?", "/guided?"), json=body).status_code == 200
    since = datetime.now(UTC) - timedelta(minutes=1)
    token = client.delete(url, headers={"x-sg-delete-reason": "manual"}).json()["restore_token"]

    async def restore(target, *, apply=True):
        result = await restore_from_archive(
            db, tenant_key=tenant, since=since, tables=[target], apply=apply
        )
        await db.commit()
        return result

    groups = "tenant_watch_groups"
    assert await restore(groups) == {groups: 1}
    assert client.put(url, json={**body, "restore_token": token}).status_code == 409
    partial = read(client, gid, scope)
    assert not partial["items"] and not partial["alerts"]
    assert await restore(table, apply=False) == {table: 1}
    assert read(client, gid, scope) == partial

    assert await restore(table) == {table: 1}
    current = read(client, gid, scope)
    if table == "tenant_watch_subscriptions":
        assert [item["bill"] for item in current["items"]] == [bill]
    else:
        assert current["alerts"]["mode"] == "off"
    assert datetime.fromisoformat(current["updated_at"]) > datetime.fromisoformat(partial["updated_at"])
    # An ON CONFLICT skip must not invalidate edits based on the successful restore.
    assert await restore(table) == {}
    assert read(client, gid, scope) == current

    stale = {"mode": "all", "expected_updated_at": partial["updated_at"]}
    edit = {
        **draft(who, gid, replacement),
        "replacement_alerts": {"mode": "all"},
        "expected_updated_at": partial["updated_at"],
    }
    for endpoint, payload in [(url, edit), (url.replace("?", "/alerts?"), stale)]:
        response = client.put(endpoint, json=payload)
        assert response.status_code == 409
        assert response.json()["detail"] == "list_changed"
    assert read(client, gid, scope) == current


async def test_ungrouped_subscription_versions_only_its_owners_default_list(db):
    from legtrack_platform import delete_guard

    tenant = "user:" + uuid.uuid4().hex
    other = "user:" + uuid.uuid4().hex
    since = datetime.now(UTC) - timedelta(minutes=1)
    await db.execute(
        text(
            "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, updated_at) "
            "VALUES (:tk, 'default', 'Default', :ts), (:tk, 'other', 'Other', :ts), "
            "(:other, 'default', 'Default', :ts)"
        ),
        {"tk": tenant, "other": other, "ts": since},
    )
    await db.execute(
        text(
            "INSERT INTO tenant_watch_subscriptions "
            "(id, tenant_key, item_type, jurisdiction, topic_terms, label, created_at, updated_at) "
            "VALUES (:id, :tk, 'topic', 'AR', '[\"tuition\"]'::jsonb, 'Tuition', :ts, :ts)"
        ),
        {"id": uuid.uuid4(), "tk": tenant, "ts": since},
    )
    await delete_guard.set_archive_context(db, actor_id=tenant, delete_reason="manual")
    await db.execute(text("DELETE FROM tenant_watch_subscriptions WHERE tenant_key = :tk"), {"tk": tenant})

    async def versions():
        rows = await db.execute(
            text(
                "SELECT tenant_key, watchlist_id, updated_at FROM tenant_watch_groups "
                "WHERE tenant_key IN (:tk, :other)"
            ),
            {"tk": tenant, "other": other},
        )
        return {(owner, gid): ts for owner, gid, ts in rows}

    before = await versions()
    transaction = await db.begin_nested()
    table = "tenant_watch_subscriptions"
    assert await restore_from_archive(db, tenant_key=tenant, since=since, tables=[table], apply=True) == {table: 1}
    after = await versions()
    assert after[tenant, "default"] > since
    assert after[tenant, "other"] == after[other, "default"] == since
    await transaction.rollback()
    assert await versions() == before
    assert not await db.scalar(
        text("SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key = :tk"), {"tk": tenant}
    )
    await db.rollback()


@pytest.mark.parametrize("scope", ["user", "org"])
@pytest.mark.parametrize("carried", [False, True])
async def test_first_metadata_edit_checks_legacy_snapshot_and_waits_for_recovery(
    guided, db, scope, carried
):
    client, who, _ = guided
    owner = "org:" + who["org_id"] if scope == "org" else "user:" + who["sub"]
    prefix = "priv-" if scope == "user" else "my-"
    gid = str(uuid.uuid4()) if carried else prefix + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}?scope={scope}"
    alerts = url.replace("?", "/alerts?")
    topic = {"type": "topic", "label": "Groundwater", "terms": ["aquifer"], "jurisdiction": "MS"}
    body = {"label": "Water", "items": [topic]}
    assert client.put(url, json=body).status_code == 200
    initial = read(client, gid, scope)
    assert initial["updated_at"] is None
    token = initial["subscription_revision"]
    assert token.startswith("rows:")
    assert client.put(alerts, json={"mode": "off", "expected_updated_at": token}).status_code == 200
    edit = {**body, "goals": ["Water rights"], "expected_updated_at": token}
    assert client.put(url, json=edit).status_code == 409
    version = read(client, gid, scope)["subscription_revision"]
    assert version != token
    # Keep the natural ID and count, but change what the matcher excludes.
    body["items"][0]["exclude_terms"] = ["annex"]
    assert client.put(url, json=body).status_code == 200
    assert client.put(alerts, json={"mode": "all", "expected_updated_at": version}).status_code == 409
    before = read(client, gid, scope)
    assert before["alerts"]["mode"] == "off"
    assert client.put(url, json={**edit, "expected_updated_at": version}).status_code == 409
    edit["expected_updated_at"] = before["subscription_revision"]
    assert client.put(url, json=edit).status_code == 200
    assert client.put(url, json=edit).status_code == 409
    saved = read(client, gid, scope)
    assert saved["updated_at"] and saved["subscription_revision"] is None
    assert saved["items"][0]["exclude_terms"] == ["annex"]

    since = datetime.now(UTC) - timedelta(minutes=1)
    assert client.delete(url, headers={"x-sg-delete-reason": "manual"}).status_code == 200
    for table in ("tenant_watch_subscriptions", "tenant_watch_groups"):
        assert await restore_from_archive(
            db, tenant_key=owner, since=since, tables=[table], apply=True
        ) == {table: 1}
        await db.commit()
        current = read(client, gid, scope)
        assert current["subscription_revision"] is None
        assert bool(current["updated_at"]) == (table == "tenant_watch_groups")
        assert client.put(url, json=edit).status_code == 409
    assert current["goals"] == edit["goals"]
