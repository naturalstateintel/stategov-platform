"""The Square golden test: today's 14-zip /api/docket/* answers must not move.

Restores the frozen production snapshot, runs the post-restore steps, stops the
clock at the snapshot time and replays every frozen request as a current app
build sends it. Each answer must match the frozen bytes, or differ only in
ways ``tests/fixtures/docket_golden/expected_diff.json`` approves. The contract
it enforces is ``docs/docket-contract.md``.

Run it alone with ``apps/platform-api/scripts/docket_golden.sh``.
"""

from __future__ import annotations

import asyncio
import csv
import fnmatch
import io
import json
import os
from collections import Counter

import asyncpg
import pytest

from legtrack_platform.docket.contract import CAPABILITY_HEADER
from legtrack_platform.docket.registry import COVERED_ZIPS

from . import harness

# The 14 zips live on 2026-10-26 (registry.PLACES).
TODAYS_ZIPS = (
    "72801",
    "71901",
    "71913",
    "72315",
    "72370",
    "72201",
    "72202",
    "72204",
    "72205",
    "72207",
    "72209",
    "72211",
    "72212",
    "72227",
)
FROZEN_ZIPS = sorted(json.loads(harness.EXPECTED_DIFF.read_text())["zips"])
GROUPS = sorted(harness.load_groups())

# Requests replayed again with other headers. A missing header and an unknown
# capability must both give the exact bytes the current build gets.
ALT_HEADERS = {
    "no headers": {},
    "unknown capability": {CAPABILITY_HEADER: "levels-v99, some-future-flag"},
}


def _alt_sample(key: str) -> bool:
    return (
        key == "GET /api/docket/places"
        or key.startswith("GET /api/docket/places/")
        or key.startswith("GET /api/docket/week?")
        or key.startswith("GET /api/docket/reps?zip=")
        or key.startswith("POST /api/docket/locate")
    )


# ---------------------------------------------------------------------------
# Fixtures: one restored database and one replay per module
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def golden_db():
    dsn = asyncio.run(harness.create_database())
    try:
        harness.migrate(dsn)
        counts = asyncio.run(harness.restore(dsn))
        asyncio.run(harness.run_post_restore(dsn))
        yield {"dsn": dsn, "counts": counts}
    finally:
        asyncio.run(harness.drop_database(dsn))


async def _replay(dsn: str) -> dict:
    groups = harness.load_groups()
    rules = harness.load_rules()
    verdicts: dict[str, list[harness.Verdict]] = {}
    alt_problems: list[str] = []
    first_city: dict[str, str | None] = {}
    async with harness.App(dsn, harness.frozen_now()) as app:
        for group, exchanges in groups.items():
            out = verdicts.setdefault(group, [])
            for ex in exchanges:
                resp = await app.call(ex["request"], harness.OLD_CLIENT_HEADERS)
                out.append(harness.judge(ex, resp, group, rules))
                if ex["key"].startswith("GET /api/docket/places/") and resp.status_code == 200:
                    first_city[ex["key"]] = _first_city(resp.json())
                if not _alt_sample(ex["key"]):
                    continue
                for label, headers in ALT_HEADERS.items():
                    alt = await app.call(ex["request"], headers)
                    if alt.status_code != resp.status_code or alt.content != resp.content:
                        alt_problems.append(f"{ex['key']} with {label}: answer differs")
    return {"verdicts": verdicts, "alt_problems": alt_problems, "first_city": first_city}


def _first_city(place: dict) -> str | None:
    """The geoid an old build names its place by (the-docket adapt.ts place_id)."""
    return next((j["geoid"] for j in place["jurisdictions"] if j["level"] == "city"), None)


def _report(result: dict) -> dict:
    approved = Counter(
        (group, rule_id)
        for group, vs in result["verdicts"].items()
        for v in vs
        for rule_id, _ in v.approved
    )
    return {
        "exchanges": sum(len(v) for v in result["verdicts"].values()),
        "byte_identical": sum(
            1 for vs in result["verdicts"].values() for v in vs if not v.approved and not v.problems
        ),
        "approved_diffs": [
            {"group": g, "rule": r, "count": n} for (g, r), n in sorted(approved.items())
        ],
        "problems": {
            g: [f"{v.key}: {p}" for v in vs for p in v.problems]
            for g, vs in result["verdicts"].items()
            if any(v.problems for v in vs)
        },
        "alt_header_problems": result["alt_problems"],
    }


@pytest.fixture(scope="module")
def replay(golden_db):
    result = asyncio.run(_replay(golden_db["dsn"]))
    report_path = os.environ.get("DOCKET_GOLDEN_REPORT")
    if report_path:
        with open(report_path, "w") as f:
            json.dump(_report(result), f, indent=2)
    return result


# ---------------------------------------------------------------------------
# The fixtures themselves
# ---------------------------------------------------------------------------


def test_every_frozen_zip_is_still_covered():
    assert sorted(g for g in GROUPS if g != "shared") == FROZEN_ZIPS == sorted(TODAYS_ZIPS)
    missing = set(FROZEN_ZIPS) - set(COVERED_ZIPS)
    assert not missing, f"covered zips dropped: {sorted(missing)}"


def test_frozen_answers_use_only_legacy_enums():
    """The frozen answers are what current builds parse; the guard must accept them."""
    bad = []
    for group, exchanges in harness.load_groups().items():
        for ex in exchanges:
            for e in harness.enum_violations(json.loads(harness.body_bytes(ex))):
                bad.append(f"{group} {ex['key']}: {e}")
    assert not bad, "\n".join(bad[:40])


def test_frozen_bodies_match_their_hashes():
    import hashlib

    for group, exchanges in harness.load_groups().items():
        for ex in exchanges:
            assert hashlib.sha256(harness.body_bytes(ex)).hexdigest() == ex["body_sha256"], (
                group,
                ex["key"],
            )


def test_expected_diff_file_is_valid():
    raw = json.loads(harness.EXPECTED_DIFF.read_text())
    assert sorted(raw["zips"]) == sorted(TODAYS_ZIPS)
    groups = harness.load_groups()
    all_keys = [ex["key"] for exs in groups.values() for ex in exs]
    ids: list[str] = []
    approvable = {"add", "remove", "change", "reorder"}
    for group, rules in harness.load_rules().items():
        keys = all_keys if group == "*" else [ex["key"] for ex in groups.get(group, [])]
        for r in rules:
            ids.append(r.id)
            assert r.op in approvable, f"{r.id}: op {r.op} can never be approved"
            assert r.ws and r.why, f"{r.id}: name the workstream and say why"
            for pattern in r.requests:
                assert any(fnmatch.fnmatchcase(k, pattern) for k in keys), (
                    f"{r.id}: request pattern {pattern!r} matches no frozen request in {group}"
                )
    dupes = [i for i, n in Counter(ids).items() if n > 1]
    assert not dupes, f"duplicate rule ids: {dupes}"


# ---------------------------------------------------------------------------
# Restore and follow targets
# ---------------------------------------------------------------------------


def test_snapshot_restores_every_row(golden_db):
    for t in harness.manifest()["tables"]:
        assert golden_db["counts"][t["table"]] == t["rows"], t["table"]


def _snapshot_ids(table: str) -> list[str]:
    t = next(t for t in harness.manifest()["tables"] if t["table"] == table)
    col = t["columns"].index("id")
    reader = csv.reader(io.StringIO(harness.snapshot_rows(table).decode()), delimiter="\t")
    return [row[col] for row in reader]


async def _follow_check(dsn: str) -> list[str]:
    targets = json.loads(harness.FOLLOW_TARGETS.read_text())
    prod = json.loads(harness.PROD_FOLLOWS.read_text())
    problems: list[str] = []
    conn = await asyncpg.connect(dsn)
    try:
        jurs = {
            r["id"]: dict(r)
            for r in await conn.fetch("select id::text, slug, level from local_jurisdictions")
        }
        bodies = {
            r["id"]: dict(r)
            for r in await conn.fetch(
                "select b.id::text, b.slug, j.slug as jurisdiction_slug, b.level, b.kind"
                " from local_bodies b join local_jurisdictions j on j.id = b.jurisdiction_id"
            )
        }
        for j in targets["jurisdictions"]:
            now = jurs.get(j["id"])
            if now is None:
                problems.append(f"jurisdiction {j['slug']} ({j['id']}) is gone")
            elif (now["slug"], now["level"]) != (j["slug"], j["level"]):
                problems.append(f"jurisdiction {j['id']}: {j['slug']}/{j['level']} -> {now}")
        for b in targets["bodies"]:
            now = bodies.get(b["id"])
            if now is None:
                problems.append(f"body {b['slug']} ({b['id']}) is gone")
                continue
            for k in ("slug", "jurisdiction_slug", "level", "kind"):
                if now[k] != b[k]:
                    problems.append(f"body {b['id']} {k}: {b[k]!r} -> {now[k]!r}")
        item_ids = _snapshot_ids("local_agenda_items")
        found = await conn.fetchval(
            "select count(*) from local_agenda_items where id = any($1::uuid[])", item_ids
        )
        if found != len(item_ids):
            problems.append(f"{len(item_ids) - found} agenda item ids from the snapshot are gone")
        for f in prod["follows"]:
            table = {"body": "local_bodies", "item": "local_agenda_items"}[f["kind"]]
            ok = await conn.fetchval(f"select 1 from {table} where id = $1::uuid", f["target_id"])
            if not ok:
                problems.append(f"production follow target {f['kind']} {f['target_id']} is gone")
    finally:
        await conn.close()
    return problems


def test_every_followable_id_and_slug_survives(golden_db):
    """Follows and push alerts store body and item ids (docket_app.follows)."""
    problems = asyncio.run(_follow_check(golden_db["dsn"]))
    assert not problems, "\n".join(problems[:40])


async def _register_devices(dsn: str) -> list[str]:
    targets = json.loads(harness.FOLLOW_TARGETS.read_text())
    body_ids = sorted(b["id"] for b in targets["bodies"])
    item_ids = sorted(_snapshot_ids("local_agenda_items"))[:50]
    problems: list[str] = []
    async with harness.App(dsn, harness.frozen_now()) as app:
        for z in FROZEN_ZIPS:
            req = {
                "method": "POST",
                "path": "/api/docket/devices",
                "params": None,
                "json": {
                    "expo_token": f"ExponentPushToken[golden-test-{z}]",
                    "platform": "ios",
                    "zip": z,
                    "body_ids": body_ids,
                    "item_ids": item_ids,
                },
            }
            resp = await app.call(req, harness.OLD_CLIENT_HEADERS)
            if resp.status_code != 201:
                problems.append(f"{z}: register answered {resp.status_code} {resp.text[:200]}")
                continue
            out = resp.json()
            if out["ignored_ids"]:
                problems.append(f"{z}: ignored follows {out['ignored_ids'][:5]}")
            if out["body_ids"] != body_ids or out["item_ids"] != item_ids:
                problems.append(f"{z}: follows not saved as sent")
    return problems


def test_a_device_can_follow_every_body_from_every_zip(golden_db, replay):
    # Depends on ``replay`` so the device rows are written after the replay.
    problems = asyncio.run(_register_devices(golden_db["dsn"]))
    assert not problems, "\n".join(problems)


# ---------------------------------------------------------------------------
# The replay
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("group", GROUPS)
def test_old_client_gets_todays_answer(replay, group):
    """A build that sends no capability header gets today's answer, byte for byte,
    except for the differences expected_diff.json approves."""
    verdicts = replay["verdicts"][group]
    # The spine-only rules never fire with DOCKET_GEO_SPINE off (production today).
    assert not [a for v in verdicts for a in v.approved if a[0].startswith("spine-")]
    problems = [f"{v.key}\n    {p}" for v in verdicts for p in v.problems]
    assert not problems, f"{len(problems)} problems in {group}:\n" + "\n".join(problems[:40])


def test_missing_or_unknown_capability_changes_nothing(replay):
    assert not replay["alt_problems"], "\n".join(replay["alt_problems"][:40])


# ---------------------------------------------------------------------------
# The same replay with the geography spine on (WS3, DOCKET_GEO_SPINE=1)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def replay_spine(golden_db, replay):
    # Depends on ``replay`` so the flag-off replay runs first, on the same rows.
    from legtrack_platform.docket import geo_spine

    prev = os.environ.get(geo_spine.FLAG)
    os.environ[geo_spine.FLAG] = "1"
    try:
        result = asyncio.run(_replay(golden_db["dsn"]))
    finally:
        if prev is None:
            os.environ.pop(geo_spine.FLAG, None)
        else:
            os.environ[geo_spine.FLAG] = prev
    report_path = os.environ.get("DOCKET_GOLDEN_REPORT")
    if report_path and os.path.getsize(report_path):
        with open(report_path) as f:
            report = json.load(f)
        report["spine_on"] = _report(result)
        with open(report_path, "w") as f:
            json.dump(report, f, indent=2)
    return result


@pytest.mark.parametrize("group", GROUPS)
def test_spine_on_old_client_gets_todays_answer(replay_spine, group):
    """With the spine on, old builds still get today's answer plus approved adds."""
    verdicts = replay_spine["verdicts"][group]
    problems = [f"{v.key}\n    {p}" for v in verdicts for p in v.problems]
    assert not problems, f"{len(problems)} problems in {group}:\n" + "\n".join(problems[:40])


def _fired(result) -> Counter:
    return Counter(
        rule_id for vs in result["verdicts"].values() for v in vs for rule_id, _ in v.approved
    )


def test_spine_on_adds_only_what_ws3_names(replay, replay_spine):
    """What the spine changes for old builds is exactly the WS3 jurisdiction adds:
    each fires once with the flag on, and nothing else changes with it."""
    rules = {r.id: r for rs in harness.load_rules().values() for r in rs}
    off, on = _fired(replay), _fired(replay_spine)
    ws3 = {r.id for r in rules.values() if r.ws == "WS3" and r.path == "jurisdictions[]"}
    only_on = {r: n for r, n in on.items() if n != off.get(r, 0)}
    assert set(only_on) <= ws3, only_on
    assert {r for r in ws3 if on.get(r)} == ws3, on
    assert all(on[r] == 1 for r in ws3), on


def test_spine_on_keeps_capability_answers_identical(replay_spine):
    assert not replay_spine["alt_problems"], "\n".join(replay_spine["alt_problems"][:40])


def test_spine_on_keeps_each_zips_first_city(replay, replay_spine):
    """An old build names its place by the first city in jurisdictions[]; the
    spine's adds go after the existing elements of their level, so it stays."""
    off, on = replay["first_city"], replay_spine["first_city"]
    assert set(off) == set(on) and {k.rsplit("/", 1)[1] for k in off} == set(TODAYS_ZIPS)
    moved = {k: (off[k], on[k]) for k in off if off[k] != on[k]}
    assert not moved, moved
    frozen = {
        ex["key"]: _first_city(json.loads(harness.body_bytes(ex)))
        for exs in harness.load_groups().values()
        for ex in exs
        if ex["key"] in off
    }
    assert frozen == off


_SEQ_SCAN = ("enable_indexscan", "enable_indexonlyscan", "enable_bitmapscan")


async def _places_72315(dsn: str) -> dict[str, list[dict]]:
    """72315 with the spine off and on, once City of Gosnell is in the registry.

    Today the spine adds City of Gosnell as a new element. When WS2/WS8 add it
    to the registry (with the spine's id, docs/docket-contract.md section 6),
    the coverage recompute gives it a row below the area cutoff (0.006), and
    the spine admits that row. get_place reads coverage rows with no ORDER BY,
    so they come back in index or heap order, whichever the planner picks;
    production and the restored snapshot already disagree on it. Here the
    rows are rewritten with Gosnell's first and the planner is held to a
    sequential scan, so it comes back first.
    """
    from legtrack_platform.docket import geo_spine

    db = dsn.rsplit("/", 1)[1]
    conn = await asyncpg.connect(dsn)
    try:
        for name in _SEQ_SCAN:
            await conn.execute(f'alter database "{db}" set {name} = off')
        async with conn.transaction():
            spine_id = await conn.fetchval(
                "select id from geo_government where key = 'place:0527700'"
            )
            await conn.execute(
                "insert into local_jurisdictions (id, slug, level, name, geoid, source_id, created_at)"
                " select $1, 'gosnell', 'city', 'City of Gosnell', '0527700', source_id, created_at"
                " from local_jurisdictions where geoid = '0507330' and level = 'city'",
                spine_id,
            )
            await conn.execute(
                "insert into local_zip_coverage (zip, jurisdiction_id, share, created_at)"
                " values ('72315', $1, 0.006, now())",
                spine_id,
            )
            rows = await conn.fetch(
                "select zip, jurisdiction_id, share, created_at from local_zip_coverage"
                " where zip = '72315' order by share >= 0.01, share"
            )
            await conn.execute("delete from local_zip_coverage where zip = '72315'")
            await conn.executemany(
                "insert into local_zip_coverage (zip, jurisdiction_id, share, created_at)"
                " values ($1, $2, $3, $4)",
                [tuple(r) for r in rows],
            )
    finally:
        await conn.close()
    req = {"method": "GET", "path": "/api/docket/places/72315", "params": None, "json": None}
    out: dict[str, list[dict]] = {}
    prev = os.environ.get(geo_spine.FLAG)
    try:
        for label, flag in (("off", None), ("on", "1")):
            if flag is None:
                os.environ.pop(geo_spine.FLAG, None)
            else:
                os.environ[geo_spine.FLAG] = flag
            async with harness.App(dsn, harness.frozen_now()) as app:
                resp = await app.call(req, harness.OLD_CLIENT_HEADERS)
                out[label] = resp.json()["jurisdictions"]
    finally:
        if prev is None:
            os.environ.pop(geo_spine.FLAG, None)
        else:
            os.environ[geo_spine.FLAG] = prev
        conn = await asyncpg.connect(dsn)
        try:
            for name in _SEQ_SCAN:
                await conn.execute(f'alter database "{db}" reset {name}')
        finally:
            await conn.close()
    return out


def test_spine_adds_trail_their_level_whatever_the_row_order(golden_db, replay, replay_spine):
    """A registry jurisdiction the spine admits below the area cutoff (City of
    Gosnell in 72315, once it is in the registry) comes after the cities the
    area rule serves, however the database returns the coverage rows. Runs
    after both replays: it changes rows."""
    got = asyncio.run(_places_72315(golden_db["dsn"]))
    off, on = got["off"], got["on"]
    assert _first_city({"jurisdictions": on}) == _first_city({"jurisdictions": off})
    old_ids = [j["id"] for j in off]
    assert [j["id"] for j in on if j["id"] in old_ids] == old_ids
    added = [i for i, j in enumerate(on) if j["id"] not in old_ids]
    assert [on[i]["name"] for i in added] == ["City of Gosnell"]
    assert all(j["level"] != "city" for j in on[added[0] + 1 :])


# ---------------------------------------------------------------------------
# Capability photos-v1: members carry ``photo``
# ---------------------------------------------------------------------------

PHOTOS_HEADERS = {**harness.OLD_CLIENT_HEADERS, CAPABILITY_HEADER: "photos-v1"}


def _serves_members(key: str) -> bool:
    return key.startswith(
        ("GET /api/docket/reps", "POST /api/docket/reps", "GET /api/docket/members/")
    ) or (
        key.startswith(("GET /api/docket/bodies/", "POST /api/docket/bodies/"))
        and key.count("/") == 4
    )


def _members(obj, out: list[dict]) -> list[dict]:
    """Every member object in an answer (a member has represents_you and seat)."""
    if isinstance(obj, dict):
        if "represents_you" in obj and "seat" in obj:
            out.append(obj)
        for v in obj.values():
            _members(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _members(v, out)
    return out


def _strip_photo(obj):
    if isinstance(obj, dict):
        return {k: _strip_photo(v) for k, v in obj.items() if k != "photo"}
    if isinstance(obj, list):
        return [_strip_photo(v) for v in obj]
    return obj


async def _replay_photos(dsn: str) -> dict:
    from legtrack_platform.api import docket as docket_api

    # State legislators cite the ArkLeg roster; local members cite their body's page.
    state_roster = docket_api._state_roster_source(None)["id"]
    problems: list[str] = []
    seen = {"answers": 0, "state": 0, "state_photo": 0, "local": 0}
    async with harness.App(dsn, harness.frozen_now()) as app:
        for exchanges in harness.load_groups().values():
            for ex in exchanges:
                if not _serves_members(ex["key"]):
                    continue
                old = await app.call(ex["request"], harness.OLD_CLIENT_HEADERS)
                new = await app.call(ex["request"], PHOTOS_HEADERS)
                key = ex["key"]
                if new.status_code != old.status_code:
                    problems.append(f"{key}: status {old.status_code} -> {new.status_code}")
                    continue
                if old.status_code != 200:
                    continue
                if new.headers.get("vary") != CAPABILITY_HEADER:
                    problems.append(f"{key}: Vary is {new.headers.get('vary')!r}")
                seen["answers"] += 1
                body = new.json()
                if _strip_photo(body) != old.json():
                    problems.append(f"{key}: answer differs beyond photo")
                ids = {s["id"] for s in body.get("sources", [])}
                for m in _members(body, []):
                    if "photo" not in m:
                        problems.append(f"{key}: member {m['id']} has no photo key")
                        continue
                    p = m["photo"]
                    if m["source_id"] == state_roster:
                        seen["state"] += 1
                        if p is not None:
                            seen["state_photo"] += 1
                            if not p["url"].startswith("https://arkleg.state.ar.us/"):
                                problems.append(f"{key}: {m['id']} photo {p['url']}")
                            if p["source_id"] not in ids or p["source_id"] != m["source_id"]:
                                problems.append(f"{key}: {m['id']} photo source unlisted")
                    else:
                        seen["local"] += 1
                        if p is not None:
                            # No local photo is approved in the snapshot.
                            problems.append(f"{key}: local member {m['id']} has a photo")
    return {"problems": problems, "seen": seen}


@pytest.fixture(scope="module")
def replay_photos(golden_db, replay):
    # Depends on ``replay`` so the legacy replay runs first, on the same rows.
    return asyncio.run(_replay_photos(golden_db["dsn"]))


def test_photos_v1_adds_only_photo(replay_photos):
    """With photos-v1, members gain ``photo`` and nothing else in the answer moves.
    State members carry their ArkLeg portrait under the ArkLeg roster source;
    local members stay null until a person approves a roster review."""
    assert not replay_photos["problems"], "\n".join(replay_photos["problems"][:40])
    seen = replay_photos["seen"]
    assert seen["answers"] > 100, seen
    assert seen["state"] and seen["state_photo"] == seen["state"], seen
    assert seen["local"], seen
