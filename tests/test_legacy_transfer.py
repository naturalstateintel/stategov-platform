"""Legacy transfers must be complete, current and safe to retry."""

import json
import sys
import uuid
from types import SimpleNamespace

import asyncpg
import pytest
from sqlalchemy import text

from legtrack_platform import follows_carry_over as carry
from legtrack_platform.workers import notification_router as router
from scripts import carry_over_legacy_follows as cli
from tests.conftest import TEST_DB_DSN, TEST_DB_URL
from tests.test_guided_lists import draft
from tests.test_guided_lists import guided as guided
from tests.test_legacy_watch_isolation import bulk as bulk
from tests.test_legacy_watch_isolation import legacy_keys as legacy_keys
from tests.test_legacy_watch_isolation import topic
from tests.test_list_alerts import _seed_bill
from tests.test_list_alerts import as_org as as_org

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=["user", "org"])
def tenant(request):
    scope = request.param
    actor = f"{scope}_{uuid.uuid4().hex}"
    return {"id": str(uuid.uuid4()), f"clerk_{scope}_id": actor}


@pytest.fixture
async def legacy_cli(tenant, monkeypatch, tmp_path):
    """Exercise the real CLI with a separate legacy schema on the test server."""
    schema = f"legacy_{uuid.uuid4().hex}"
    core = await asyncpg.connect(TEST_DB_DSN)
    await core.execute(f"CREATE SCHEMA {schema}")
    try:
        await core.execute(f"""
            CREATE TABLE {schema}.tenants(id text, clerk_org_id text, clerk_user_id text);
            CREATE TABLE {schema}.watchlists(id text, tenant_id text, name text, archived_at timestamp);
            CREATE TABLE {schema}.watchlist_items(
                id text, watchlist_id text, item_type text, jurisdiction text,
                bill_id text, committee_name text, topic_label text, hearing_label text,
                legislator_id text, legislator_name text
            )
        """)
        source = tenant["id"]
        group = str(uuid.uuid4())
        await core.execute(
            f"INSERT INTO {schema}.tenants VALUES ($1,$2,$3)",
            source, tenant.get("clerk_org_id"), tenant.get("clerk_user_id"),
        )
        await core.execute(
            f"INSERT INTO {schema}.watchlists VALUES ($1,$2,'Education',NULL)", group, source
        )
        await core.executemany(
            f"INSERT INTO {schema}.watchlist_items "
            "(id,watchlist_id,item_type,jurisdiction,legislator_id) "
            "VALUES ($1,$2,'legislator','AR',$3)",
            [(str(uuid.uuid4()), group, ref) for ref in ("first", "second")],
        )
        separator = "&" if "?" in TEST_DB_DSN else "?"
        monkeypatch.setenv("LEGACY_APP_DATABASE_URL", f"{TEST_DB_DSN}{separator}search_path={schema}")
        monkeypatch.setenv("CORE_DATABASE_URL", TEST_DB_URL)

        async def run(*, apply, expected):
            path = tmp_path / f"{uuid.uuid4().hex}.json"
            args = ["carry_over_legacy_follows.py", "--report", str(path)]
            if apply:
                args.append("--apply")
            monkeypatch.setattr(sys, "argv", args)
            assert await cli.main() == expected
            return json.loads(path.read_text())

        yield core, schema, run
    finally:
        await core.execute(f"DROP SCHEMA {schema} CASCADE")
        await core.close()


async def test_active_legacy_editor_blocks_apply_only(tenant, legacy_cli):
    core, schema, run = legacy_cli
    source, owner = tenant["id"], carry.owner_key(tenant)
    async with core.transaction():
        await core.execute(f"LOCK TABLE {schema}.watchlist_items IN ROW EXCLUSIVE MODE")
        await run(apply=False, expected=0)
        refusal = await run(apply=True, expected=1)
        assert "lock the legacy tables" in refusal["error"]
        assert not await core.fetchval(
            "SELECT EXISTS (SELECT FROM tenant_watch_subscriptions WHERE tenant_key=$1) "
            "OR EXISTS (SELECT FROM tenant_watch_settings WHERE tenant_key=$2 AND superseded_at IS NOT NULL)",
            owner, source,
        )
    retry = await run(apply=True, expected=0)
    assert retry["follows_written"] == 2
    assert retry["superseded_legacy_tenants"] == [source]


async def test_unresolved_retry_and_completed_replay(tenant, legacy_cli, bulk):
    core, schema, run = legacy_cli
    source, owner = tenant["id"], carry.owner_key(tenant)
    await core.execute(
        f"UPDATE {schema}.watchlist_items SET legislator_id=NULL WHERE legislator_id='second'"
    )

    async def state():
        refs = await core.fetchval(
            "SELECT array_agg(legislator_ref ORDER BY legislator_ref) "
            "FROM tenant_watch_subscriptions WHERE tenant_key=$1", owner,
        )
        frozen = await core.fetchval(
            "SELECT superseded_by FROM tenant_watch_settings "
            "WHERE tenant_key=$1 AND superseded_at IS NOT NULL", source,
        )
        return refs, frozen

    for apply in (False, True):
        rejected = await run(apply=apply, expected=1)
        assert rejected["unresolved"] and rejected["follows_written"] == 0
        assert not rejected["superseded_legacy_tenants"] and not rejected["settings_owners"]
        assert await state() == (None, None)

    await core.execute(
        f"UPDATE {schema}.watchlist_items SET legislator_id='second' WHERE legislator_id IS NULL"
    )
    dry = await run(apply=False, expected=0)
    assert dry["owners"][0]["after"] == 2 and dry["follows_written"] == 0
    assert await state() == (None, None)
    applied = await run(apply=True, expected=0)
    assert applied["follows_written"] == 2
    assert await state() == (["first", "second"], owner)
    assert bulk(source).status_code == 410
    assert (await run(apply=True, expected=0))["follows_written"] == 0

    # A subsequent edit on the receiving account must survive both modes.
    await core.execute(
        "DELETE FROM tenant_watch_subscriptions WHERE tenant_key=$1 AND legislator_ref='second'",
        owner,
    )
    for apply in (False, True):
        replay = await run(apply=apply, expected=1)
        assert replay["already_superseded"] == [source]
        assert replay["follows_written"] == 0
        assert replay["owners"][0]["after"] == 1 and not replay["owners"][0]["match"]
        assert await state() == (["first"], owner)


async def _settings(core, key, emails=(), members=()):
    await core.execute(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_emails, notify_clerk_user_ids) "
        "VALUES ($1,$2::jsonb,$3::jsonb) ON CONFLICT (tenant_key) DO UPDATE SET "
        "notify_emails=excluded.notify_emails, notify_clerk_user_ids=excluded.notify_clerk_user_ids",
        key, json.dumps(emails), json.dumps(members),
    )


async def _assert_refused(legacy_cli, owner, *sources):
    core, _, run = legacy_cli

    async def snapshot():
        return await core.fetch(
            "SELECT * FROM tenant_watch_settings WHERE tenant_key=ANY($1::text[]) ORDER BY tenant_key",
            [owner, *sources],
        ), await core.fetch(
            "SELECT * FROM tenant_watch_subscriptions WHERE tenant_key=$1 ORDER BY id", owner,
        )

    before = await snapshot()
    for apply in (False, True):
        refused = await run(apply=apply, expected=1)
        assert refused["error"] and refused["follows_written"] == 0
        assert not refused["settings_owners"] and not refused["superseded_legacy_tenants"]
        assert await snapshot() == before


@pytest.mark.parametrize("change", ["email", "member", "settings_only", "no_destination_settings"])
async def test_existing_guided_list_keeps_its_audience(tenant, legacy_cli, guided, db, change):
    core, schema, run = legacy_cli
    source, owner = tenant["id"], carry.owner_key(tenant)
    scope, actor = owner.split(":", 1)
    client, who, _ = guided
    who["sub" if scope == "user" else "org_id"] = actor
    gid = ("priv-start-" if scope == "user" else "my-start-") + uuid.uuid4().hex
    bid, bill = await _seed_bill("Unrelated client")
    body = {**draft(who, gid, bill), "initial_alerts": {"mode": "all"}}
    result = client.put(f"/api/follows/groups/{gid}/guided?scope={scope}", json=body)
    assert result.status_code == 200, result.text
    sub = await core.fetchval(
        "SELECT id FROM tenant_watch_subscriptions WHERE tenant_key=$1 AND watchlist_id=$2",
        owner, gid,
    )
    assert sub
    event = SimpleNamespace(
        tenant_key=owner, user_id=None, bill_id=bid, event_type="status_changed",
        subscription_item_id=sub,
    )

    async def addresses():
        recipients = await router._recipients(db, event, router._PolicyCache(), router.ListAlertGate())
        return {r.key for r in recipients if r.key.startswith("addr:")}

    if change == "settings_only":
        await core.execute(f"DELETE FROM {schema}.watchlist_items")
    if change == "no_destination_settings":
        await core.execute("DELETE FROM tenant_watch_settings WHERE tenant_key=$1", owner)
    addr = "legacy-client@example.invalid"
    members = [who["sub"]]
    if change == "member":
        await _settings(core, source, members=[*members, "user_unrelated"])
    else:
        await _settings(core, source, [addr], members)
    assert await addresses() == set()
    await _assert_refused(legacy_cli, owner, source)
    assert await addresses() == set()

    # An independent operator correction aligns both audiences. The existing
    # list sees exactly the same email recipient before and after the retry.
    await _settings(core, source, [addr], members)
    await _settings(core, owner, [addr], members)
    assert await addresses() == {"addr:" + addr}
    await run(apply=False, expected=0)
    applied = await run(apply=True, expected=0)
    assert applied["follows_written"] == (0 if change == "settings_only" else 2)
    assert applied["superseded_legacy_tenants"] == [source]
    assert await addresses() == {"addr:" + addr}


@pytest.mark.parametrize("source_settings", [True, False])
async def test_existing_destination_address_cannot_inherit_incoming_alerts(
    tenant, legacy_cli, source_settings,
):
    core, _, _ = legacy_cli
    source, owner = tenant["id"], carry.owner_key(tenant)
    await _settings(core, owner, ["other-client@example.invalid"])
    if source_settings:
        await _settings(core, source)
    await _assert_refused(legacy_cli, owner, source)


async def test_only_matching_audiences_can_share_a_new_destination(tenant, legacy_cli):
    core, schema, run = legacy_cli
    source, owner = tenant["id"], carry.owner_key(tenant)
    second, group = str(uuid.uuid4()), str(uuid.uuid4())
    await core.execute(
        f"INSERT INTO {schema}.tenants VALUES ($1,$2,$3)",
        second, tenant.get("clerk_org_id"), tenant.get("clerk_user_id"),
    )
    await core.execute(f"INSERT INTO {schema}.watchlists VALUES ($1,$2,'Health',NULL)", group, second)
    await core.execute(
        f"INSERT INTO {schema}.watchlist_items (id,watchlist_id,item_type,legislator_id) "
        "VALUES ($1,$2,'legislator','third')", str(uuid.uuid4()), group,
    )
    await _settings(core, source, ["one@example.invalid"])
    await _assert_refused(legacy_cli, owner, source, second)
    await _settings(core, second, ["two@example.invalid"])
    await _assert_refused(legacy_cli, owner, source, second)
    await _settings(core, second, ["one@example.invalid"])
    await run(apply=False, expected=0)
    applied = await run(apply=True, expected=0)
    assert applied["follows_written"] == 3
    assert set(applied["superseded_legacy_tenants"]) == {source, second}
    assert json.loads(await core.fetchval(
        "SELECT notify_emails FROM tenant_watch_settings WHERE tenant_key=$1", owner,
    )) == ["one@example.invalid"]


async def test_post_write_extra_recipient_rolls_back(tenant, legacy_cli, monkeypatch):
    core, _, run = legacy_cli
    source, owner = tenant["id"], carry.owner_key(tenant)
    await _settings(core, source, ["intended@example.invalid"])
    original = carry._write

    async def add_unexpected_recipient(db, plan, owners, moved):
        count = await original(db, plan, owners, moved)
        await db.execute(
            text("UPDATE tenant_watch_settings SET notify_emails=notify_emails || "
                 "CAST(:extra AS jsonb) WHERE tenant_key=:owner"),
            {"extra": json.dumps(["unrelated@example.invalid"]), "owner": owner},
        )
        return count

    monkeypatch.setattr(carry, "_write", add_unexpected_recipient)
    await run(apply=False, expected=0)
    rejected = await run(apply=True, expected=1)
    assert rejected["follows_written"] == 0 and not rejected["superseded_legacy_tenants"]
    assert not await core.fetchval(
        "SELECT EXISTS (SELECT FROM tenant_watch_subscriptions WHERE tenant_key=$1) "
        "OR EXISTS (SELECT FROM tenant_watch_settings WHERE tenant_key=$1 "
        "OR (tenant_key=$2 AND superseded_at IS NOT NULL))", owner, source,
    )


async def test_post_write_parity_failure_rolls_back(tenant, legacy_cli, monkeypatch):
    core, _, run = legacy_cli
    original = carry.upsert_follow

    async def omit_second(db, values):
        if values["legislator_ref"] != "second":
            await original(db, values)

    monkeypatch.setattr(carry, "upsert_follow", omit_second)
    report = await run(apply=True, expected=1)
    assert report["follows_written"] == 0
    assert not report["superseded_legacy_tenants"]
    assert not await core.fetchval(
        "SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key=$1", carry.owner_key(tenant)
    )
    assert not await core.fetchval(
        "SELECT count(*) FROM tenant_watch_settings WHERE tenant_key=$1", tenant["id"]
    )


@pytest.mark.parametrize("change", ["replace", "remove", "add"])
async def test_accepted_update_between_read_and_apply(tenant, change, bulk, db, legacy_keys):
    source, owner = tenant["id"], carry.owner_key(tenant)
    legacy_keys.update((source, owner))
    group = str(uuid.uuid4())
    item = topic(group)
    assert bulk(source, item).status_code == 200
    await db.execute(
        text("UPDATE tenant_watch_settings SET notify_cadence='daily' WHERE tenant_key=:key"),
        {"key": source},
    )
    rows = await db.execute(
        text("SELECT * FROM tenant_watch_subscriptions WHERE tenant_key=:key"), {"key": source}
    )
    settings = await db.execute(
        text("SELECT * FROM tenant_watch_settings WHERE tenant_key=:key"), {"key": source}
    )
    plan = carry.build_plan(
        [tenant], [{"id": group, "tenant_id": source, "name": "Education"}],
        [{**item, "topic_label": "Coverage"}], list(rows.mappings()), list(settings.mappings()),
    )
    assert plan.follows[0]["topic_terms"] == ["schools"]
    assert plan.settings[owner]["notify_cadence"] == "daily"
    await db.commit()

    # The actual legacy endpoint commits independently after the plan's read.
    updated = dict(item, topic_terms=["new coverage"])
    items = {"replace": [updated], "remove": [], "add": [updated, topic(group)]}[change]
    assert bulk(source, *items).status_code == 200
    if change != "replace":
        with pytest.raises(ValueError, match="unresolved"):
            await carry.apply_plan(db, plan)
        # Test the transaction before rollback, too. A rejected plan must not
        # have inserted even the otherwise transferable item or settings.
        assert not await db.scalar(
            text("SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key=:key"),
            {"key": owner},
        )
        assert not await db.scalar(
            text("SELECT count(*) FROM tenant_watch_settings WHERE tenant_key=:owner "
                 "OR (tenant_key=:source AND superseded_at IS NOT NULL)"),
            {"owner": owner, "source": source},
        )
        await db.rollback()
        assert bulk(source, *items).status_code == 200
        return

    assert await carry.apply_plan(db, plan) == 1
    await db.commit()
    saved = await db.execute(
        text("SELECT s.topic_terms, a.notify_cadence FROM tenant_watch_subscriptions s "
             "JOIN tenant_watch_settings a USING (tenant_key) WHERE s.tenant_key=:owner"),
        {"owner": owner},
    )
    assert tuple(saved.one()) == (["new coverage"], "weekly")
    assert bulk(source).status_code == 410
