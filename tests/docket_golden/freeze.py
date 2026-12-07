"""Freeze the golden /api/docket/* answers from the snapshot.

Run only when the snapshot itself is refreshed (never in the same landing as
a code change, or the golden test would bless whatever the code does):

    cd apps/platform-api
    uv run python -m tests.docket_golden.freeze

It restores the snapshot into a scratch database on the test server
(TEST_DATABASE_URL), runs the post-restore steps, stops the clock at the
snapshot's ``captured_at``, walks the requests below for each covered zip and
writes ``tests/fixtures/docket_golden/responses/<zip>.json.gz`` plus
``shared.json.gz`` and ``follow_targets.json``.

Requests per zip: place, week (this week and last), reps (by zip and by the
zip's centre point, GET and POST), locate (GET and POST), boundaries for all
nine layers, and every body page in the zip (GET and POST). Shared:
the place list, every meeting the zip answers show, the items of every week
answer and of each body's newest meetings, every member the reps answers
list, and two uncovered-zip errors.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

from legtrack_platform.docket.parsing import CHICAGO

from . import harness

LAYERS = (
    "zcta",
    "city",
    "county",
    "school_district",
    "state_house",
    "state_senate",
    "city_ward",
    "jp_district",
    "school_zone",
)
API = "/api/docket"


def _get(path: str, **params) -> dict:
    return {"method": "GET", "path": API + path, "params": params or None, "json": None}


def _post(path: str, body: dict, **params) -> dict:
    return {"method": "POST", "path": API + path, "params": params or None, "json": body}


async def _walk(app: harness.App, zips: list[str]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    seen: set[str] = set()
    meetings: set[str] = set()
    items: set[str] = set()
    members: set[str] = set()

    async def take(group: str, req: dict) -> dict | None:
        key = harness.request_key(req)
        if key in seen:
            return None
        seen.add(key)
        resp = await app.call(req, harness.OLD_CLIENT_HEADERS)
        groups.setdefault(group, []).append(harness.exchange(req, resp))
        is_json = resp.headers.get("content-type", "").startswith("application/json")
        return resp.json() if is_json and resp.status_code == 200 else None

    def note_meetings(cards: list[dict] | None, with_items: bool = True) -> None:
        # Item details cost about 0.2 s each (history scan), so the frozen set
        # is the items the week answers show, plus each body's newest meeting.
        for i, c in enumerate(cards or []):
            meetings.add(c["id"])
            if with_items or i == 0:
                items.update(it["id"] for it in c.get("items") or [])

    await take("shared", _get("/places"))
    today = harness.frozen_now().astimezone(CHICAGO).date()
    for z in zips:
        place = await take(z, _get(f"/places/{z}")) or {}
        for week in (
            await take(z, _get("/week", zip=z)),
            await take(z, _get("/week", zip=z, date=(today - timedelta(days=7)).isoformat())),
        ):
            if week:
                note_meetings(week.get("upcoming"))
                note_meetings(week.get("recent"))
                note_meetings(week.get("next"))
        reps = await take(z, _get("/reps", zip=z)) or {}
        for g in reps.get("groups", []):
            members.update(m["id"] for m in g.get("members", []))
        center = place.get("center")
        if center:
            lat, lng = str(center["lat"]), str(center["lng"])
            await take(z, _get("/locate", lat=lat, lng=lng))
            await take(z, _post("/locate", {"lat": lat, "lng": lng}))
            await take(z, _get("/reps", zip=z, lat=lat, lng=lng))
            await take(z, _post("/reps", {"zip": z, "lat": lat, "lng": lng}))
        for layer in LAYERS:
            await take(z, _get("/boundaries", zip=z, layer=layer))
        for b in place.get("bodies", []):
            page = await take(z, _get(f"/bodies/{b['id']}", zip=z))
            if page:
                note_meetings(page.get("upcoming"), with_items=False)
                note_meetings(page.get("recent"), with_items=False)
                if page.get("next"):
                    note_meetings([page["next"]])
                for m in page.get("members", []):
                    members.add(m["id"])
            if center:
                await take(z, _post(f"/bodies/{b['id']}", {"zip": z, "lat": lat, "lng": lng}))
    # Errors an old build already handles.
    await take("shared", _get("/places/10001"))
    await take("shared", _get("/week", zip="10001"))
    for mid in sorted(meetings):
        await take("shared", _get(f"/meetings/{mid}"))
    for iid in sorted(items):
        await take("shared", _get(f"/items/{iid}"))
    for pid in sorted(members):
        await take("shared", _get(f"/members/{pid}"))
    return groups


async def _follow_targets(dsn: str) -> dict:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        jurs = [
            dict(r)
            for r in await conn.fetch(
                "select id::text, slug, level, name from local_jurisdictions order by slug"
            )
        ]
        bodies = [
            dict(r)
            for r in await conn.fetch(
                "select b.id::text, b.slug, j.slug as jurisdiction_slug, b.level, b.kind, b.name"
                " from local_bodies b join local_jurisdictions j on j.id = b.jurisdiction_id"
                " order by b.slug"
            )
        ]
        item_count = await conn.fetchval("select count(*) from local_agenda_items")
    finally:
        await conn.close()
    return {
        "_why": (
            "Every body and jurisdiction a device can follow or a push alert can name, "
            "with the id and slug it has in production. docket_app.follows stores "
            "(kind, target_id) with kind body or item; ids must never change. "
            "Regenerated only with the snapshot."
        ),
        "captured_at": harness.manifest()["captured_at"],
        "jurisdictions": jurs,
        "bodies": bodies,
        "agenda_items": item_count,
    }


async def _main() -> None:
    from legtrack_platform.docket.registry import COVERED_ZIPS

    dsn = await harness.create_database()
    try:
        await asyncio.to_thread(harness.migrate, dsn)
        await harness.restore(dsn)
        await harness.run_post_restore(dsn)
        async with harness.App(dsn, harness.frozen_now()) as app:
            groups = await _walk(app, list(COVERED_ZIPS))
        for name, exchanges in groups.items():
            harness.write_group(name, exchanges)
        harness.FOLLOW_TARGETS.write_text(json.dumps(await _follow_targets(dsn), indent=2) + "\n")
        total = sum(len(v) for v in groups.values())
        print(f"froze {total} exchanges in {len(groups)} groups")
        for name, exchanges in groups.items():
            print(f"  {name}: {len(exchanges)}")
    finally:
        await harness.drop_database(dsn)


if __name__ == "__main__":
    asyncio.run(_main())
