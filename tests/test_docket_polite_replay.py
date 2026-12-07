"""Replay of one recorded production ingest run through the polite layer.

tests/fixtures/docket_polite/replay_run.json holds the 620 requests the
ingester sent to government and vendor sites in its run of 2026-10-26 14:03 UTC
(build_replay.py builds it from that run's log; model calls are left out).
Today every one of them reaches the site on every run, four runs a day.

The replay sends the same requests, with the roles the code gives them, run
after run for 34 days of simulated time, against a fake web. Nothing leaves
the machine. The fake web is the worst case for us: it never sends an ETag or
Last-Modified (so no 304s), every robots.txt is missing (404), and posted
documents change ten times more often than the database has seen (about 1 in
8,000 documents per run measured; 1 in 500 used here). Each week every site
with documents posts a new one. The geocoder cache uses the shorter TTL.

It proves two things the plan asks for: one request at a time per host
bucket, while different buckets run at once; and a full run's request count
falls by at least half (to 310 or fewer) once documents settle.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from legtrack_platform.docket import geocache, polite, store

FIXTURE = Path(__file__).parent / "fixtures" / "docket_polite" / "replay_run.json"
START = datetime(2026, 10, 26, 14, 3, tzinfo=UTC)
RUNS_PER_DAY = 4
DAYS = 34
# Measured: 121 changes across about 1,000 documents and 3 weeks of runs, nearly
# all of them rosters. Ten times that, floored at 1 in 500 per run.
CHURN = max(10 * 0.00012, 0.002)
TODAY = 620
TARGET = TODAY // 2


def _load() -> list[dict]:
    return json.loads(FIXTURE.read_text())["requests"]


def _unit(*parts: object) -> float:
    h = hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()
    return int(h[:8], 16) / 2**32


async def _no_wait(seconds: float) -> None:
    await asyncio.sleep(0)


class FakeWeb:
    def __init__(self, status: dict[str, int]) -> None:
        self.status = status
        self.version: dict[str, int] = {}
        self.received = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.hosts: set[str] = set()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.received += 1
        self.hosts.add(request.url.host)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            url = str(request.url)
            code = self.status.get(url, 200)
            if 300 <= code < 400:
                return httpx.Response(code, headers={"Location": url + "&next=1"})
            return httpx.Response(code, content=self.body(url))
        finally:
            self.in_flight -= 1

    def body(self, url: str) -> bytes:
        return f"<html><body>{url} version {self.version.get(url, 0)}</body></html>".encode()


async def _simulate(settle: bool = True) -> dict:
    recorded = _load()
    status = {r["url"]: r["status"] for r in recorded if r["url"]}
    web = FakeWeb(status)
    hosts = polite.MemoryHostStore()
    cache = polite.MemoryCache()
    # local_source_documents as get_doc keeps it: url -> (sha256, changed_at).
    # Documents the run had already stored hold their recorded changed_at.
    db: dict[str, tuple[str, datetime]] = {}
    for r in recorded:
        if r["role"] == "document" and r.get("changed_at"):
            digest = polite.digest_of(web.body(r["url"]), r["digest"])
            db[r["url"]] = (digest, datetime.fromisoformat(r["changed_at"]))
    doc_hosts = sorted({r["host"] for r in recorded if r["role"] == "document"})
    geocoded: dict[str, datetime] = {}
    counts: list[int] = []
    max_bucket = 0
    served_from_cache = 0
    plan = list(recorded)

    for run in range(DAYS * RUNS_PER_DAY):
        now = START + timedelta(hours=6 * run)
        if run and run % (7 * RUNS_PER_DAY) == 0:
            for host in doc_hosts:
                plan.append(
                    {
                        "method": "GET",
                        "host": host,
                        "url": f"https://{host}/new-posting/week-{run // 28}.pdf",
                        "status": 200,
                        "role": "document",
                        "digest": "raw",
                        "kind": "agenda",
                    }
                )
        for r in plan:
            if r["role"] == "document" and run and _unit(r["url"], run) < CHURN:
                web.version[r["url"]] = web.version.get(r["url"], 0) + 1

        t = polite.PoliteTransport(
            httpx.MockTransport(web),
            config=polite.PoliteConfig(settle=settle),
            hosts=hosts,
            cache=cache,
            now=lambda now=now: now,
            sleep=_no_wait,
        )
        before = web.received

        async def one(r: dict, t=t, now=now) -> None:
            ext = polite.extensions(r["role"])
            stored = r.get("kind") is not None and r["role"] == "document"
            if stored:
                old = db.get(r["url"])
                ext = polite.extensions(
                    polite.DOCUMENT,
                    digest=r.get("digest") or polite.DIGEST_RAW,
                    sha256=old[0] if old else None,
                    changed_at=old[1] if old else None,
                )
            resp = await t.handle_async_request(
                httpx.Request(r["method"], r["url"], extensions=ext)
            )
            body = await resp.aread()
            if stored and resp.status_code == 200 and not store.served_from_cache(resp):
                digest = polite.digest_of(body, r.get("digest") or polite.DIGEST_RAW)
                old = db.get(r["url"])
                if old is None or old[0] != digest:
                    db[r["url"]] = (digest, now)

        async def geocodes(t=t, now=now) -> None:
            # ingest.geocode_location: the cache first, the geocoder on a miss.
            for r in plan:
                if r["role"] != "geocode":
                    continue
                k = r["geocode_key"]
                if k in geocoded and geocoded[k] > now:
                    continue
                url = f"https://geocoding.geo.census.gov/geocoder/locations/onelineaddress?k={k}"
                await t.handle_async_request(
                    httpx.Request("GET", url, extensions=polite.extensions(polite.PRIVATE))
                )
                geocoded[k] = now + geocache.MISS_TTL

        await asyncio.gather(geocodes(), *(one(r) for r in plan if r["role"] != "geocode"))
        counts.append(web.received - before)
        max_bucket = max([max_bucket] + [b.max_in_flight for b in t.buckets.values()])
        served_from_cache += t.stats.get("polite_served_from_cache", 0)
        assert t.stats.get("http_requests", 0) + 1 == counts[-1]  # + stategov.io (exempt)

    return {
        "counts": counts,
        "max_bucket": max_bucket,
        "max_global": web.max_in_flight,
        "served_from_cache": served_from_cache,
        "hosts": web.hosts,
    }


def test_fixture_is_one_full_run_with_no_model_calls():
    recorded = _load()
    assert len(recorded) == TODAY
    assert not any(r["host"] == "openrouter.ai" for r in recorded)
    # Addresses are kept only as hashes.
    assert all(r["url"] is None for r in recorded if r["role"] == "geocode")
    roles = {r["role"] for r in recorded}
    assert roles == {"listing", "document", "reference", "geocode"}


def test_replay_one_request_per_bucket_and_half_the_requests():
    result = asyncio.run(_simulate())
    counts = result["counts"]
    # Buckets ran side by side, never two requests at once within one.
    assert result["max_global"] > 1
    assert result["max_bucket"] == 1
    assert "openrouter.ai" not in result["hosts"]
    steady = sum(counts[-4:]) / 4
    print(
        f"\nrequests per run: today {TODAY}, first run {counts[0]}, second {counts[1]},"
        f" day 7 {counts[7 * RUNS_PER_DAY]}, day 14 {counts[14 * RUNS_PER_DAY]},"
        f" day 30 {counts[30 * RUNS_PER_DAY]}, last four {counts[-4:]} (mean {steady:.0f})"
    )
    assert counts[0] < TODAY
    assert steady <= TARGET, counts[-8:]


def test_replay_without_settle_asks_for_every_document():
    """DOCKET_POLITE_SETTLE unset (the default): no document or reference is
    served without asking, so every stored document's retrieved_at moves as it
    does today. The saving then comes from the geocode cache alone."""
    result = asyncio.run(_simulate(settle=False))
    counts = result["counts"]
    assert result["served_from_cache"] == 0
    assert result["max_bucket"] == 1
    steady = sum(counts[-4:]) / 4
    print(f"\nwithout settle: first run {counts[0]}, last four {counts[-4:]} (mean {steady:.0f})")
    assert steady < TODAY
