"""Postgres transactions and scoped readback for first-list creation."""

import asyncio
import uuid

import asyncpg
import pytest

from legtrack_platform import auth
from legtrack_platform.api import follows
from tests.conftest import TEST_DB_DSN
from tests.test_list_alerts import _seed_bill
from tests.test_list_alerts import as_org as as_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
def guided(as_org, monkeypatch):
    client, claims = as_org
    announced = []

    async def noop(*args, **kwargs):
        return None

    async def capture(*args, **kwargs):
        announced.append(kwargs["list_id"])

    monkeypatch.setattr(auth, "_fetch_clerk_email", noop)
    monkeypatch.setattr(follows.cal_push, "sync_org_if_enabled", noop)
    monkeypatch.setattr(follows.cal_push, "sync_clerk_user_if_enabled", noop)
    monkeypatch.setattr(follows.watchlist_additions, "announce", capture)
    return client, claims, announced


def draft(who, gid, *measures):
    return {
        "expected_user_id": who["sub"],
        "expected_org_id": who.get("org_id"),
        "initial_alerts": {"mode": "off"},
        "label": "Schools",
        "goals": ["Curriculum"],
        "items": [{"type": "bill", "session_code": "2025R", "bill": m} for m in measures],
        "app_state": {"v": 1, "list": {"id": gid, "bills": [f"2025R:{m}" for m in measures]}},
    }


async def counts(who, gid, scope):
    owner = "org:" + who["org_id"] if scope == "org" else "user:" + who["sub"]
    db = await asyncpg.connect(TEST_DB_DSN)
    try:
        return [
            await db.fetchval(
                f"SELECT count(*) FROM tenant_watch_{table} WHERE tenant_key=$1 AND watchlist_id=$2",
                owner,
                gid,
            )
            for table in ("groups", "group_alerts", "subscriptions")
        ]
    finally:
        await db.close()


def read(client, gid, scope):
    groups = client.get(f"/api/follows?scope={scope}").json()["groups"]
    return next((g for g in groups if g["id"] == gid), None)


async def test_personal_goal_only_and_stale_org_replay(guided):
    client, who, announced = guided
    org = who.pop("org_id")
    gid = "priv-start-" + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}"
    body = draft(who, gid)
    assert client.put(url + "/guided", json=body).status_code == 422
    assert client.put(url + "/guided?scope=user", json=body).json() == {
        "accepted": 0,
        "removed": 0,
        "unresolved": [],
    }
    assert await counts(who, gid, "user") == [1, 1, 0]
    assert read(client, gid, "user")["alerts"]["mode"] == "off"

    # A stale device no longer has a server copy. Neither legacy PUT may
    # recreate it as a team list, even for an administrator.
    assert client.delete(url, headers={"x-sg-delete-reason": "manual"}).status_code == 200
    who["org_id"] = org
    for suffix, payload in [
        ("/guided?scope=user", body),
        ("/guided?scope=org", draft(who, gid)),
        ("?scope=org", body),
        ("/alerts?scope=org", body["initial_alerts"]),
    ]:
        res = client.put(url + suffix, json=payload)
        assert res.status_code == 403
        assert res.json()["detail"] == "guided_owner_mismatch"
    assert await counts(who, gid, "org") == [0, 0, 0]
    assert await counts(who, gid, "user") == [0, 0, 0]
    who["sub"] = "user_peer_" + uuid.uuid4().hex
    assert read(client, gid, "org") is None
    assert not announced


async def test_owner_permissions_and_cap_leave_no_preference(guided, monkeypatch):
    client, who, announced = guided
    gid = "my-start-" + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}/guided?scope=org"
    body = draft(who, gid)
    for key in ("expected_org_id", "expected_user_id"):
        assert client.put(url, json={**body, key: "other"}).status_code == 403
        assert client.put(url, json={k: v for k, v in body.items() if k != key}).status_code == 422
    who["org_role"] = "org:viewer"
    assert client.put(url, json=body).status_code == 403
    who["org_role"] = "org:admin"
    monkeypatch.setattr(follows, "MAX_GROUPS_PER_OWNER", 0)
    assert client.put(url, json=body).status_code == 413
    assert await counts(who, gid, "org") == [0, 0, 0]
    assert not announced


async def test_mixed_missing_and_hidden_bills_retry_only_after_available(guided):
    client, who, announced = guided
    gid = "priv-start-" + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}/guided?scope=user"
    _, first = await _seed_bill("First bill")
    bid, second = await _seed_bill("Second bill")
    missing = "SB" + uuid.uuid4().hex[:10]
    db = await asyncpg.connect(TEST_DB_DSN)
    overlay = uuid.uuid4()
    try:
        await db.execute(
            "INSERT INTO editorial_overlays (id, jurisdiction, operator_id, operator_name, target_type, "
            "target_id, overlay_kind, slot, payload, created_by, updated_by) "
            """VALUES ($1,'AR','op','Desk','bill',$2,'hide_bill','hide','{"reason":"Test"}','op','op')""",
            overlay,
            bid,
        )
        for measures, bad in [
            ([missing], missing),
            ([first, missing], missing),
            ([first, second], second),
        ]:
            result = client.put(url, json=draft(who, gid, *measures))
            assert result.status_code == 200
            assert result.json() == {"accepted": 0, "removed": 0, "unresolved": [f"bill/{bad}"]}
            assert await counts(who, gid, "user") == [0, 0, 0]
    finally:
        await db.execute("UPDATE editorial_overlays SET expires_at=now() WHERE id=$1", overlay)
        await db.close()

    payload = draft(who, gid, first, second, first)
    assert client.put(url, json=payload).json()["accepted"] == 2
    assert await counts(who, gid, "user") == [1, 1, 2]
    group = read(client, gid, "user")
    assert {i["bill"] for i in group["items"]} == {first, second}
    assert not announced


async def test_invalid_alert_choice_rolls_back_list_and_subscriptions(guided):
    client, who, announced = guided
    gid = "my-start-" + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}/guided?scope=org"
    _, bill = await _seed_bill("Subscribable bill")
    body = draft(who, gid, bill)
    assert client.put(url, json={**body, "items": []}).status_code == 400
    assert client.put(url, json={**body, "initial_alerts": {"mode": "stages"}}).status_code == 400
    assert await counts(who, gid, "org") == [0, 0, 0]
    assert not announced


async def test_concurrent_create_and_lost_response_never_overwrite(guided):
    client, who, announced = guided
    gid = "my-start-" + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}/guided?scope=org"
    _, bill = await _seed_bill("One bill")
    body = draft(who, gid, bill)
    body["initial_alerts"] = {"mode": "stages", "stages": ["final"]}
    results = await asyncio.gather(
        *(asyncio.to_thread(client.put, url, json=body) for _ in range(2))
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    for replay in [body, {**body, "label": "Other", "initial_alerts": {"mode": "off"}}]:
        res = client.put(url, json=replay)
        assert res.status_code == 409 and res.json()["detail"] == "guided_exists"
    group = read(client, gid, "org")
    assert group["label"] == "Schools" and group["alerts"]["stages"] == ["final"]
    assert [i["bill"] for i in group["items"]] == [bill]
    assert await counts(who, gid, "org") == [1, 1, 1]
    assert await counts(who, gid, "user") == [0, 0, 0]
    assert announced == [gid]


async def test_abort_after_both_writes_is_atomic(guided, monkeypatch):
    client, who, announced = guided
    gid = "my-start-" + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}/guided?scope=org"
    _, bill = await _seed_bill("Roll back both")

    async def abort(*args, **kwargs):
        raise follows.HTTPException(503, detail="test abort before commit")

    monkeypatch.setattr(follows, "ensure_settings", abort)
    assert client.put(url, json=draft(who, gid, bill)).status_code == 503
    assert await counts(who, gid, "org") == [0, 0, 0]
    assert not announced


@pytest.mark.parametrize("scope", ["user", "org"])
@pytest.mark.parametrize("ordinary_undo", [True, False])
async def test_deleted_list_rejects_every_replay_until_explicit_undo(guided, scope, ordinary_undo):
    client, who, announced = guided
    gid = ("my-start-" if scope == "org" else "priv-start-") + uuid.uuid4().hex
    base = f"/api/follows/groups/{gid}"
    url = f"{base}/guided?scope={scope}"
    ordinary = f"{base}?scope={scope}"
    _, bill = await _seed_bill("Retired list")
    body = draft(who, gid, bill)
    assert client.put(url, json=body).status_code == 200
    expected = [gid] if scope == "org" else []
    headers = {"x-sg-delete-reason": "manual"}
    token = client.delete(ordinary, headers=headers).json()["restore_token"]
    for endpoint, payload in [
        (url, body),
        (ordinary, body),
        (f"{base}/alerts?scope={scope}", {"mode": "off"}),
        (url, {**body, "restore_token": str(uuid.uuid4())}),
    ]:
        response = client.put(endpoint, json=payload)
        assert response.status_code == 410 and response.json()["detail"] == "list_deleted"
    assert read(client, gid, scope) is None
    assert await counts(who, gid, scope) == [0, 0, 0]
    assert announced == expected
    # A failed Undo must not consume the token. Only the matching deletion
    # can be undone, even across a subsequent delete of the same list.
    missing = draft(who, gid, "HB999999")
    assert client.put(url, json={**missing, "restore_token": token}).json()["unresolved"]
    assert client.put(url, json=body).status_code == 410
    undo = {**body, "restore_token": token}
    assert client.put(ordinary if ordinary_undo else url, json=undo).status_code == 200
    assert read(client, gid, scope)["alerts"]["mode"] == "off"
    assert client.put(url, json=undo).status_code == 409
    assert announced == expected * 2
    assert client.delete(ordinary, headers=headers).json()["restore_token"] != token
    assert client.put(url, json=undo).status_code == 410
    assert await counts(who, gid, scope) == [0, 0, 0]


async def test_stale_edit_cannot_overwrite_newer_version_or_cross_owners(guided):
    client, _who, _ = guided
    gid = "my-" + uuid.uuid4().hex
    path = f"/api/follows/groups/{gid}"
    url = path + "?scope=org"
    body = {"label": "Original", "items": [], "goals": ["Schools"]}
    assert client.put(url, json=body).status_code == 200
    version = read(client, gid, "org")["updated_at"]
    edit = {**body, "label": "Corrected", "expected_updated_at": version}
    assert client.put(url, json=edit).status_code == 200
    assert client.put(url, json={**edit, "label": "Stale"}).status_code == 409
    assert read(client, gid, "org")["label"] == "Corrected"
    assert client.delete(url, headers={"x-sg-delete-reason": "manual"}).status_code == 200
    assert client.put(url, json=body).status_code == 410
    assert client.put(path, json=body).status_code == 200


async def test_undo_receipt_is_private_to_deleting_actor(guided):
    client, who, announcements = guided
    gid = "my-start-" + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}?scope=org"
    create = url.replace("?", "/guided?")
    _, bill = await _seed_bill("Team Undo")
    body = draft(who, gid, bill)
    assert client.put(create, json=body).status_code == 200
    headers = {"x-sg-delete-reason": "manual"}
    creator = dict(who)
    peer = {**creator, "sub": "user_peer_" + uuid.uuid4().hex, "org_role": "org:editor"}
    who.update(peer)
    assert client.delete(url, headers=headers).status_code == 403
    who.update(creator)
    token = client.delete(url, headers=headers).json()["restore_token"]
    who.update(peer)
    denied = client.delete(url, headers=headers)
    assert denied.status_code == 403 and token not in denied.text
    undo = {**body, "expected_user_id": peer["sub"], "restore_token": token}
    for route in (url, create):
        assert client.put(route, json=undo).status_code == 410
    assert await counts(who, gid, "org") == [0, 0, 0]
    assert announcements == [gid]
    who.update(creator)
    assert client.delete(url, headers=headers).json()["restore_token"] == token
    assert client.put(create, json={**body, "restore_token": token}).status_code == 200


@pytest.mark.parametrize("scope", ["user", "org"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_archive_recovery_unlocks_list_and_invalidates_first_undo(guided, db, scope, legacy):
    from datetime import UTC, datetime, timedelta

    from tests.test_data_loss_guardrails import restore_from_archive

    client, who, _ = guided
    gid = "my-" + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}?scope={scope}"
    alerts = url.replace("?", "/alerts?")
    _, bill = await _seed_bill("Archive restore")
    body = draft(who, gid, bill)
    if legacy:
        body = {"label": body["label"], "items": body["items"]}
    assert client.put(url, json=body).status_code == 200
    assert client.put(alerts, json={"mode": "off"}).status_code == 200
    headers = {"x-sg-delete-reason": "manual"}
    token = client.delete(url, headers=headers).json()["restore_token"]
    tenant = "org:" + who["org_id"] if scope == "org" else "user:" + who["sub"]
    since = datetime.now(UTC) - timedelta(minutes=2)
    preview = await restore_from_archive(db, tenant_key=tenant, since=since, apply=False)
    assert preview["tenant_watch_subscriptions"] == 1
    await db.commit()
    assert client.put(url, json=body).status_code == 410
    # A preference alone cannot supersede deletion. Restoring subscriptions
    # alone must also take the list lock and invalidate an old legacy receipt.
    if legacy:
        await restore_from_archive(
            db, tenant_key=tenant, since=since, tables=["tenant_watch_group_alerts"], apply=True
        )
        await db.commit()
        assert client.put(url, json=body).status_code == 410
    await restore_from_archive(
        db, tenant_key=tenant, since=since,
        tables=["tenant_watch_subscriptions"] if legacy else None, apply=True,
    )
    await db.commit()
    assert await counts(who, gid, scope) == [0 if legacy else 1, 1, 1]
    assert client.put(url, json={**body, "restore_token": token}).status_code == 409
    assert client.put(url, json={**body, "label": "Restored"}).status_code == 200
    assert client.put(alerts, json={"mode": "all"}).status_code == 200
    assert client.delete(url, headers=headers).json()["restore_token"] != token
    assert client.put(url, json={**body, "restore_token": token}).status_code == 410


async def test_skipped_subscription_restore_keeps_receipt(guided, db):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import text

    from tests.test_data_loss_guardrails import restore_from_archive

    client, who, _ = guided
    gid = "my-" + uuid.uuid4().hex
    tenant = "org:" + who["org_id"]
    url = f"/api/follows/groups/{gid}?scope=org"
    _, bill = await _seed_bill("Skipped archive row")
    body = {"label": "Legacy", "items": draft(who, gid, bill)["items"]}
    assert client.put(url, json=body).status_code == 200
    token = client.delete(url, headers={"x-sg-delete-reason": "manual"}).json()["restore_token"]
    # Simulate an existing subscription with the same primary key. An
    # ON CONFLICT skip must not count as a successful operator recovery.
    await db.execute(
        text("INSERT INTO tenant_watch_subscriptions "
             "SELECT (jsonb_populate_record(NULL::tenant_watch_subscriptions, row_data)).* "
             "FROM tenant_row_archive WHERE table_name = 'tenant_watch_subscriptions' "
             "AND tenant_key = :tk AND row_data->>'watchlist_id' = :gid"),
        {"tk": tenant, "gid": gid},
    )
    restored = await restore_from_archive(
        db, tenant_key=tenant, since=datetime.now(UTC) - timedelta(minutes=2),
        tables=["tenant_watch_subscriptions"], apply=True,
    )
    assert restored == {}
    retained = await db.scalar(
        text("SELECT restore_token FROM tenant_watch_deletions "
             "WHERE tenant_key = :tk AND watchlist_id = :gid"),
        {"tk": tenant, "gid": gid},
    )
    assert str(retained) == token
    await db.rollback()


@pytest.mark.parametrize("scope", ["user", "org"])
async def test_alert_and_group_writes_share_a_version(guided, scope):
    client, who, _ = guided
    gid = ("priv-start-" if scope == "user" else "my-start-") + uuid.uuid4().hex
    url = f"/api/follows/groups/{gid}?scope={scope}"
    alerts = url.replace("?", "/alerts?")
    body = draft(who, gid)
    assert client.put(url.replace("?", "/guided?"), json=body).status_code == 200
    version = read(client, gid, scope)["updated_at"]
    final = {"mode": "stages", "stages": ["final"]}
    assert client.put(alerts, json=final).status_code == 200
    stale = {"mode": "all", "expected_updated_at": version}
    assert client.put(alerts, json=stale).status_code == 409
    edit = {**body, "label": "Local", "expected_updated_at": version, "replacement_alerts": {"mode": "all"}}
    assert client.put(url, json=edit).status_code == 409
    current = read(client, gid, scope)
    assert current["alerts"]["stages"] == ["final"] and current["label"] == "Schools"
    edit["expected_updated_at"] = current["updated_at"]
    assert client.put(url, json={**edit, "replacement_alerts": {"mode": "stages"}}).status_code == 400
    assert read(client, gid, scope)["label"] == "Schools"
    assert client.put(url, json=edit).status_code == 200
    saved = read(client, gid, scope)
    assert not saved["alerts"] and saved["label"] == "Local"
    assert client.put(url, json=edit).status_code == 409


async def test_migration_preserves_roster_and_receipts_across_rollback(db):
    """Exercise the release boundary in a disposable schema inside this transaction."""
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    from sqlalchemy import text

    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    revision = scripts.get_revision("20261225_watch_deletions")
    assert revision.down_revision == "20261225_leg_roster_status"
    assert revision in list(scripts.iterate_revisions(scripts.get_current_head(), "base"))
    roster = scripts.get_revision(revision.down_revision).module
    migration = revision.module

    def round_trip(session):
        connection = session.connection()
        schema = "rollback_" + uuid.uuid4().hex
        connection.execute(text(f"CREATE SCHEMA {schema}"))
        connection.execute(text(f"SET LOCAL search_path TO {schema}"))
        with Operations.context(MigrationContext.configure(connection)):
            connection.execute(text(
                "CREATE TABLE legislators (jurisdiction text, arkleg_member_id text, chamber text, district text)"
            ))
            connection.execute(text("INSERT INTO legislators VALUES ('AR', '688', 'H', NULL)"))
            roster.upgrade()
            connection.execute(text("UPDATE legislators SET last_seen_in_roster_at = now()"))
            member = text("SELECT roster_status, member_type, district, last_seen_in_roster_at FROM legislators")
            original = connection.execute(member).one()
            assert original[:3] == ("elect", "Representative-Elect", "13")
            assert original[3] is not None
            migration.upgrade()
            assert connection.execute(member).one() == original
            connection.execute(text(
                "INSERT INTO tenant_watch_deletions (tenant_key, watchlist_id, deleted_by, restore_token) "
                "VALUES ('user:a', 'shared-id', 'a', gen_random_uuid()), "
                "('org:b', 'shared-id', 'c', gen_random_uuid())"
            ))
            markers = text("SELECT * FROM tenant_watch_deletions ORDER BY tenant_key")
            before = connection.execute(markers).all()
            assert len(before) == 2
            migration.downgrade()
            assert connection.execute(member).one() == original
            assert connection.execute(markers).all() == before
            migration.upgrade()
            assert connection.execute(member).one() == original
            assert connection.execute(markers).all() == before

    try:
        await db.run_sync(round_trip)
    finally:
        await db.rollback()
