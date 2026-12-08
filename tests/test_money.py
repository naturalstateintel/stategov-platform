"""Money: the core's cached copy of Arkansas Watch (api/money.py, money/*).

Covers:
  1. The legislator -> Candidate filer matcher (ported case for case from the
     legacy app's tests) and the pure ledger shapers.
  2. The read-through cache: a second read never touches upstream, a stale
     copy is served (and marked) when Arkansas Watch is down, 404s are cached,
     and inputs that would reach upstream SQL are refused.
  3. Endpoints: a legislator's money (match + hide-not-guess), filer ledger
     segments, donor recipients linked to legislators by filer id, search,
     status, and the MCP mirror's upstream-shaped payloads.

Upstream is faked by patching money.watch.fetch_upstream. Every test uses
fresh ids and names, so cached rows from other tests never collide.
"""

import os
import random
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from legtrack_platform.money import shape, watch
from legtrack_platform.money.match import pick_candidate_filer, strip_name_suffix

TEST_DB_DSN = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:5433/legtrack_test"
).replace("postgresql+asyncpg://", "postgresql://")


def filer(**kw):
    base = {
        "filer_id": 1,
        "filer_type": "Candidate",
        "entity_name_raw": None,
        "last_name": None,
        "first_name": None,
        "committee_name": None,
        "total_contributions": 0,
        "total_expenditures": 0,
        "n_contributions": 0,
        "n_expenditures": 0,
        "min_year": None,
        "max_year": None,
    }
    return {**base, **kw}


# ── 1. Matcher ──────────────────────────────────────────────────────────────


def test_exact_first_and_last():
    m = pick_candidate_filer(
        [filer(filer_id=7, first_name="Sarah", last_name="Sanders")], "Sarah", "Sanders"
    )
    assert m and m.filer["filer_id"] == 7 and m.confidence == "exact" and m.alternates == 0


def test_prefix_is_partial():
    m = pick_candidate_filer([filer(first_name="Robert", last_name="Jones")], "Rob", "Jones")
    assert m and m.confidence == "partial"


def test_requires_last_name_and_candidate_type():
    assert (
        pick_candidate_filer([filer(first_name="Sarah", last_name="Sander")], "Sarah", "Sanders")
        is None
    )
    assert (
        pick_candidate_filer(
            [
                filer(
                    filer_type="Political Action Committee", first_name="Sarah", last_name="Sanders"
                )
            ],
            "Sarah",
            "Sanders",
        )
        is None
    )


def test_exact_beats_partial_then_most_raised_and_counts_alternates():
    m = pick_candidate_filer(
        [
            filer(filer_id=1, first_name="Jon", last_name="Smith", total_contributions=900_000),
            filer(filer_id=2, first_name="Jonathan", last_name="Smith", total_contributions=100),
            filer(filer_id=3, first_name="Jonathan", last_name="Smith", total_contributions=50_000),
        ],
        "Jonathan",
        "Smith",
    )
    assert m and m.filer["filer_id"] == 3 and m.confidence == "exact" and m.alternates == 2


def test_quoted_goes_by_and_nicknames():
    assert (
        pick_candidate_filer(
            [filer(first_name='Phillip "Justin"', last_name="Boyd")], "Justin", "Boyd"
        ).confidence
        == "exact"
    )
    for legal, nick, last in [
        ("Melissa", "Missy", "Irvin"),
        ("David", "Dave", "Wallace"),
        ("Zachary", "Zack", "Gramlich"),
    ]:
        assert (
            pick_candidate_filer([filer(first_name=legal, last_name=last)], nick, last).confidence
            == "partial"
        )


def test_suffixes_initials_and_crosswalk():
    assert (
        pick_candidate_filer(
            [filer(first_name="Alexander", last_name="Holladay")], "Alex B.", "Holladay"
        ).confidence
        == "partial"
    )
    assert (
        pick_candidate_filer(
            [filer(first_name="James", last_name="Hickey")], "Jimmy", "Hickey, Jr"
        ).confidence
        == "partial"
    )
    assert strip_name_suffix("Beaty, Jr.") == "Beaty"
    assert strip_name_suffix("Hickey, Jr") == "Hickey"
    assert strip_name_suffix("Womack") == "Womack"
    assert (
        pick_candidate_filer(
            [filer(first_name="Robert", last_name="Hawk")], "RJ", "Hawk"
        ).confidence
        == "partial"
    )
    assert (
        pick_candidate_filer([filer(first_name="Robert", last_name="Hawk")], "TJ", "Hawk") is None
    )
    assert (
        pick_candidate_filer([filer(first_name="Mark", last_name="Johnson")], "Blake", "Johnson")
        is None
    )
    assert (
        pick_candidate_filer([filer(first_name="Lewis", last_name="Gilmore")], "Sam", "Gilmore")
        is None
    )
    assert (
        pick_candidate_filer(
            [filer(first_name="Lewis", last_name="Gilmore")], "Ben", "Gilmore"
        ).confidence
        == "exact"
    )
    m = pick_candidate_filer(
        [
            filer(filer_id=934, first_name="Mark", last_name="Johnson"),
            filer(filer_id=648, first_name="Lowell", last_name="Johnson"),
        ],
        "Blake",
        "Johnson",
    )
    assert m and m.filer["filer_id"] == 648


# ── 1b. Shapers ─────────────────────────────────────────────────────────────


def test_unreadable_names_stay_none():
    assert shape.readable_name("Unknown") is None
    assert shape.readable_name("  ") is None
    assert shape.readable_name(None) is None
    rows = shape.spending(
        {"expenditureItems": [{"id": 1, "payee_name": "Unknown payee", "amount": 5}]}
    )
    assert rows[0]["payee"] is None


def test_filters_and_sorts():
    donors = [
        {
            "groupId": "a",
            "name": "Acme PAC",
            "total": 500.0,
            "count": 1,
            "kind": "organization",
            "sourceType": "Political Action Committee",
        },
        {
            "groupId": "b",
            "name": None,
            "total": 900.0,
            "count": 2,
            "kind": "person",
            "sourceType": "Individual",
        },
        {
            "groupId": "c",
            "name": "Bea Smith",
            "total": 50.0,
            "count": 1,
            "kind": "person",
            "sourceType": "Individual",
        },
    ]
    assert [d["groupId"] for d in shape.filter_donors(donors)] == ["b", "a", "c"]
    assert [d["groupId"] for d in shape.filter_donors(donors, kind="person", min_amount=100)] == [
        "b"
    ]
    assert [d["groupId"] for d in shape.filter_donors(donors, sort="name")] == ["a", "c", "b"]
    assert [
        d["groupId"] for d in shape.filter_donors(donors, source_type="Political Action Committee")
    ] == ["a"]
    receipts = [
        {
            "id": "1",
            "date": "2024-01-02",
            "donor": "Acme",
            "amount": 10.0,
            "recovered": False,
            "sourceType": None,
        },
        {
            "id": "2",
            "date": "2025-03-04",
            "donor": None,
            "amount": 99.0,
            "recovered": True,
            "sourceType": None,
        },
    ]
    assert [r["id"] for r in shape.filter_receipts(receipts)] == ["2", "1"]
    assert [r["id"] for r in shape.filter_receipts(receipts, recovered_only=True)] == ["2"]
    assert [r["id"] for r in shape.filter_receipts(receipts, year=2024)] == ["1"]
    assert [r["id"] for r in shape.filter_receipts(receipts, sort="name")] == ["1", "2"]


def test_input_validation_guards_upstream():
    assert watch.valid_search(" Walmart  Inc ") == "walmart inc"
    assert watch.valid_search("a") is None
    for bad in ["x'; DROP TABLE filers;--", "a%b", "naïve\x00"]:
        with pytest.raises(watch.BadInputError):
            watch.valid_search(bad)
    with pytest.raises(watch.BadInputError):
        watch.valid_group_id("../etc")
    with pytest.raises(watch.BadInputError):
        watch.valid_filer_id(0)
    assert watch.filer_path(5) == "/api/filers/5?limit=500"


# ── 2/3. Cache + endpoints ──────────────────────────────────────────────────


class FakeWatch:
    def __init__(self):
        self.routes: dict[str, tuple[int, object]] = {}
        self.calls: list[str] = []
        self.down = False

    async def __call__(self, path: str):
        self.calls.append(path)
        if self.down:
            raise watch.WatchUnavailableError(f"{path}: down")
        return self.routes.get(path, (404, {}))


@pytest.fixture
def upstream(monkeypatch) -> FakeWatch:
    fake = FakeWatch()
    monkeypatch.setattr(watch, "fetch_upstream", fake)
    return fake


def _fid() -> int:
    return random.randint(10_000_000, 2_000_000_000)


def _detail(fid: int, name: str, **extra) -> dict:
    return {
        "filer": {
            "filer_id": fid,
            "filer_type": "Candidate",
            "committee_name": name,
            "total_contributions": 1500.0,
            "total_expenditures": 200.0,
            "n_contributions": 3,
            "n_expenditures": 1,
            "first_seen_snapshot": "2026-04-17",
            "last_seen_snapshot": "2026-07-13",
        },
        "donors": [
            {
                "groupId": "g1",
                "name": "Acme PAC",
                "nParties": 1,
                "total": 1000,
                "nContributions": 1,
                "kind": "organization",
                "primarySourceType": "Political Action Committee",
            },
            {
                "groupId": "g2",
                "name": "Unknown",
                "nParties": 1,
                "total": 500,
                "nContributions": 2,
                "kind": "person",
                "primarySourceType": "Individual",
            },
        ],
        "fundingSummary": {"non_itemized_total": 0, "non_itemized_count": 0},
        "sourceTypeBreakdown": [
            {"source_type": "Individual", "total": 500, "n_contributions": 2, "n_donors": 1}
        ],
        "timeseries": [{"date": "2024-05", "amount": 1000}, {"date": "2025-01", "amount": 500}],
        "expenditureTimeseries": [{"date": "2025-02", "amount": 200}],
        "transactions": [
            {
                "id": "r1",
                "date": "2025-01-03",
                "from_id": "g2",
                "from_name": "Unknown",
                "amount": 250,
                "source": "ocr_paper",
                "report_name": "2025 January Monthly",
                "report_filed_date": "2025-02-01",
            },
            {
                "id": "r2",
                "date": "2024-05-01",
                "from_id": "g1",
                "from_name": "Acme PAC",
                "amount": 1000,
                "source": "api",
                "report_name": "2024 May Monthly",
                "report_filed_date": None,
            },
        ],
        "sourceBreakdown": {"api": 1000, "ocr_paper": 500, "api_n": 1, "ocr_paper_n": 2},
        "spendingCategories": [
            {
                "category": "Rent",
                "categoryGroup": "Operations & Overhead",
                "total": 200,
                "n_transactions": 1,
            }
        ],
        "expenditureItems": [
            {
                "id": "e1",
                "date": "2025-02-02",
                "amount": 200,
                "category": "Rent",
                "payee_name": "Landlord LLC",
                "payee_group_id": "g9",
            }
        ],
        **extra,
    }


async def _legislator(first: str, last: str, jurisdiction: str = "AR") -> uuid.UUID:
    lid = uuid.uuid4()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, first_name, last_name, full_name, party, chamber) "
            "VALUES ($1,$2,$3,$4,$5,$6,'R','S')",
            lid,
            jurisdiction,
            f"M{lid.hex[:8]}",
            first,
            last,
            f"{first} {last}",
        )
    finally:
        await conn.close()
    return lid


async def _age_cache(path: str, hours: int) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "UPDATE money_watch_cache SET fetched_at = $2 WHERE path = $1",
            path,
            datetime.now(UTC) - timedelta(hours=hours),
        )
    finally:
        await conn.close()


def _surname() -> str:
    return "Zz" + "".join(random.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(10))


@pytest.mark.asyncio
async def test_cache_reads_once_serves_stale_and_caches_404(endpoint_client, upstream):
    fid = _fid()
    upstream.routes[watch.filer_path(fid)] = (200, _detail(fid, "Pat Example"))

    r1 = endpoint_client.get(f"/api/money/filers/{fid}?segment=donors")
    r2 = endpoint_client.get(f"/api/money/filers/{fid}?segment=receipts")
    assert r1.status_code == 200 and r2.status_code == 200
    assert upstream.calls.count(watch.filer_path(fid)) == 1
    body = r1.json()
    assert body["source"]["record"] == f"/api/filers/{fid}"
    assert body["stale"] is False and body["fetchedAt"]

    await _age_cache(watch.filer_path(fid), 30)
    upstream.down = True
    r3 = endpoint_client.get(f"/api/money/filers/{fid}")
    assert r3.status_code == 200 and r3.json()["stale"] is True

    upstream.down = False
    missing = _fid()
    assert endpoint_client.get(f"/api/money/filers/{missing}").status_code == 404
    assert endpoint_client.get(f"/api/money/filers/{missing}").status_code == 404
    assert upstream.calls.count(watch.filer_path(missing)) == 1

    upstream.down = True
    assert endpoint_client.get(f"/api/money/filers/{_fid()}").status_code == 502


@pytest.mark.asyncio
async def test_filer_segments_keep_provenance(endpoint_client, upstream):
    fid = _fid()
    upstream.routes[watch.filer_path(fid)] = (200, _detail(fid, "Pat Example"))

    donors = endpoint_client.get(f"/api/money/filers/{fid}?segment=donors&kind=person").json()
    assert donors["rows"] == [
        {
            "groupId": "g2",
            "name": None,
            "total": 500.0,
            "count": 2,
            "kind": "person",
            "sourceType": "Individual",
        }
    ]
    assert donors["provenance"] == {
        "baseline": 1000.0,
        "baselineCount": 1,
        "recovered": 500.0,
        "recoveredCount": 2,
    }
    assert donors["filer"]["minYear"] == 2024 and donors["filer"]["maxYear"] == 2025
    assert donors["legislator"] is None

    receipts = endpoint_client.get(
        f"/api/money/filers/{fid}?segment=receipts&recoveredOnly=true"
    ).json()
    assert [r["id"] for r in receipts["rows"]] == ["r1"]
    assert receipts["rows"][0]["donor"] is None
    assert receipts["rows"][0]["report"] == "2025 January Monthly"
    assert receipts["rows"][0]["reportFiledDate"] == "2025-02-01"

    spending = endpoint_client.get(f"/api/money/filers/{fid}?segment=spending").json()
    assert spending["rows"][0]["payee"] == "Landlord LLC"
    assert spending["categories"][0]["group"] == "Operations & Overhead"

    trends = endpoint_client.get(f"/api/money/filers/{fid}?segment=trends").json()
    assert trends["byYear"] == [{"year": 2024, "total": 1000.0}, {"year": 2025, "total": 500.0}]


@pytest.mark.asyncio
async def test_legislator_money_matches_and_links_donor_recipients(endpoint_client, upstream):
    last = _surname()
    lid = await _legislator("Melissa", last)
    fid = _fid()
    q = watch.valid_search(last)
    upstream.routes[watch.filer_search_path(q)] = (
        200,
        [
            filer(
                filer_id=fid,
                first_name="Melissa",
                last_name=last.upper(),
                committee_name=f"Melissa {last}",
            )
        ],
    )
    upstream.routes[watch.filer_path(fid)] = (200, _detail(fid, f"Melissa {last}"))

    body = endpoint_client.get(f"/api/money/legislators/{lid}").json()
    assert body["matched"] is True and body["confidence"] == "exact"
    assert body["filer"]["id"] == fid
    assert body["totals"]["raised"] == 1500.0
    assert body["topDonors"][0]["name"] == "Acme PAC"
    assert body["recentReceipts"][0]["recovered"] is True
    assert body["source"]["record"] == f"/api/filers/{fid}"

    gid = "grp" + uuid.uuid4().hex[:12]
    other = _fid()
    upstream.routes[watch.group_path(gid)] = (
        200,
        {
            "group": {
                "group_id": gid,
                "group_name": "Acme PAC",
                "n_parties": 2,
                "total_contributions": 3000,
                "kind": "organization",
            },
            "variants": [
                {
                    "party_id": "p1",
                    "canonical_name": "ACME PAC",
                    "canonical_state": "AR",
                    "canonical_zip5": "72201",
                }
            ],
            "recipients": [
                {"filerId": fid, "name": f"Melissa {last}", "total": 1000},
                {"filerId": other, "name": "Some Committee", "total": 2000},
            ],
            "transactions": [
                {
                    "id": "t1",
                    "date": "2024-05-01",
                    "to_id": f"f-{fid}",
                    "to_name": f"Melissa {last}",
                    "amount": 1000,
                }
            ],
        },
    )
    donor = endpoint_client.get(f"/api/money/donors/{gid}?contextFilerId={fid}").json()
    assert donor["toContext"] == 1000.0
    assert donor["donor"]["legislatorsFunded"] == 1
    linked = {r["filerId"]: r["legislator"] for r in donor["recipients"]}
    assert linked[fid]["id"] == str(lid)
    assert linked[other] is None
    only = endpoint_client.get(f"/api/money/donors/{gid}?sittingOnly=true").json()
    assert [r["filerId"] for r in only["recipients"]] == [fid]
    assert donor["recentGifts"][0]["filerId"] == fid

    upstream.routes[watch.group_search_path(q)] = (200, [])
    found = endpoint_client.get(f"/api/money/search?q={last}").json()
    assert [leg["id"] for leg in found["legislators"]] == [str(lid)]
    assert found["filers"][0]["legislator"]["id"] == str(lid)


@pytest.mark.asyncio
async def test_unmatched_legislator_hides_and_other_states_skip(endpoint_client, upstream):
    last = _surname()
    lid = await _legislator("Blake", last)
    upstream.routes[watch.filer_search_path(watch.valid_search(last))] = (
        200,
        [filer(filer_id=_fid(), first_name="Mark", last_name=last)],
    )
    assert endpoint_client.get(f"/api/money/legislators/{lid}").json() == {
        "matched": False,
        "reason": "no_filer",
        "legislatorId": str(lid),
    }
    ms = await _legislator("Ann", _surname(), jurisdiction="MS")
    assert endpoint_client.get(f"/api/money/legislators/{ms}").json()["reason"] == "jurisdiction"
    assert endpoint_client.get(f"/api/money/legislators/{uuid.uuid4()}").status_code == 404


@pytest.mark.asyncio
async def test_mirror_returns_upstream_shapes(endpoint_client, upstream):
    fid = _fid()
    detail = _detail(fid, "Pat Example")
    upstream.routes[watch.filer_path(fid)] = (200, detail)
    body = endpoint_client.get(f"/api/money/watch/api/filers/{fid}?limit=1").json()
    assert body["filer"] == detail["filer"]
    assert len(body["transactions"]) == 1
    assert body["sourceBreakdown"] == detail["sourceBreakdown"]

    term = _surname()
    rows = [filer(filer_id=i) for i in range(60)]
    upstream.routes[watch.filer_search_path(term.lower())] = (200, rows[:50])
    got = endpoint_client.get(f"/api/money/watch/api/filers?search={term}&limit=50").json()
    assert len(got) == 50
    assert endpoint_client.get("/api/money/watch/api/filers?search=x%3B%20drop").status_code == 400
    assert endpoint_client.get("/api/money/watch/api/entity-groups/..%2Fx").status_code in (
        400,
        404,
    )


@pytest.mark.asyncio
async def test_status_reports_freshness(endpoint_client, upstream):
    upstream.routes[watch.top_filers_path()] = (
        200,
        [
            filer(filer_id=1, last_seen_snapshot="2026-07-13"),
            filer(filer_id=2, last_seen_snapshot="2026-04-17"),
        ],
    )
    body = endpoint_client.get("/api/money/status").json()
    assert body["source"]["name"] == "Arkansas Watch"
    assert body["datasetAsOf"] == "2026-07-13"
    assert body["lastRefreshedAt"]
    assert body["legislatorsTotal"] >= 1


@pytest.mark.asyncio
async def test_fetch_upstream_treats_railway_fallback_and_collection_404_as_unavailable(
    monkeypatch,
):
    import httpx

    def fake_client(response: httpx.Response):
        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                return response

        return _Client

    # Railway edge fallback 404 on a single filer must NOT cache as 404.
    fallback = httpx.Response(
        404,
        headers={"x-railway-fallback": "true"},
        json={"status": "error", "code": 404, "message": "Application not found"},
    )
    monkeypatch.setattr(watch.httpx, "AsyncClient", fake_client(fallback))
    with pytest.raises(watch.WatchUnavailableError, match="fallback 404"):
        await watch.fetch_upstream("/api/filers/123?limit=500")

    # Plain 404 on a collection search path is also an upstream outage (empty search is 200 []).
    plain_404 = httpx.Response(404, json={"detail": "Not Found"})
    monkeypatch.setattr(watch.httpx, "AsyncClient", fake_client(plain_404))
    with pytest.raises(watch.WatchUnavailableError, match="collection endpoint"):
        await watch.fetch_upstream("/api/filers?search=huck&limit=50")
    with pytest.raises(watch.WatchUnavailableError, match="collection endpoint"):
        await watch.fetch_upstream("/api/entity-groups?search=acme&limit=25")

    # Genuine single-record 404 without Railway fallback stays a cacheable (404, {}).
    assert await watch.fetch_upstream("/api/filers/999999?limit=500") == (404, {})
