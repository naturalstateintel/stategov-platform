"""Committee roster scraper + GET /api/committees/{id}/members.

Parser tests run against captured real ArkLeg HTML (no DB). The ingest +
endpoint test seeds via raw asyncpg, runs ingest_committee_rosters with
injected fixture fetchers (no network), and reads back through the endpoint.
"""

import os
import uuid

import asyncpg
import pytest

from legtrack_platform.workers.arkleg_committee_roster import (
    biennium_param,
    ingest_committee_rosters,
    parse_committee_list,
    parse_roster,
)
from tests.conftest import TEST_DB_DSN

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _fixture(name: str) -> str:
    with open(os.path.join(FIXTURES, name)) as f:
        return f.read()


# ── parser tests (no DB) ─────────────────────────────────────────────────


def test_parse_roster_real_html() -> None:
    members = parse_roster(_fixture("committee_roster_005.html"))
    assert len(members) >= 50  # Joint Budget is large
    names = {m.full_name for m in members}
    assert "Jonathan Dismang" in names  # whitespace collapsed, no newlines
    by_name = {m.full_name: m for m in members}
    assert by_name["Jonathan Dismang"].role == "co_chair"
    assert by_name["Jonathan Dismang"].chamber == "S"
    assert {m.role for m in members} <= {"chair", "co_chair", "vice_chair", "member"}


def test_parse_committee_list_real_html() -> None:
    committees = parse_committee_list(_fixture("committee_list.html"))
    assert len(committees) >= 20
    codes = {code: name for code, name in committees}
    assert "000" in codes
    assert "COUNCIL" in codes["000"].upper()


# ── ingest + endpoint test (DB) ──────────────────────────────────────────

_LIST_HTML = """
<a href="/Committees/Detail?code=900&ddBienniumSession=2025/2025R">HOUSE TEST COMMITTEE {run}</a>
"""

_ROSTER_HTML = """
<div role="row">
  <div class="measureTitle col-md-3" aria-colindex="1" role="gridcell">Chair</div>
  <div class="col-md-4" aria-colindex="2" role="gridcell">House</div>
  <div class="col-md-5" aria-colindex="3" role="gridcell">Representative
    <a href="/Legislators/Detail?member=A.+Member&ddBienniumSession=2025/2025R">Alice Member {run}</a>
  </div>
</div>
<div role="row">
  <div class="measureTitle col-md-3" aria-colindex="1" role="gridcell"></div>
  <div class="col-md-4" aria-colindex="2" role="gridcell">House</div>
  <div class="col-md-5" aria-colindex="3" role="gridcell">Representative
    <a href="/Legislators/Detail?member=B.+Other&ddBienniumSession=2025/2025R">Bob Other {run}</a>
  </div>
</div>
<div role="row">
  <div class="measureTitle col-md-3" aria-colindex="1" role="gridcell"></div>
  <div class="col-md-4" aria-colindex="2" role="gridcell">House</div>
  <div class="col-md-5" aria-colindex="3" role="gridcell">Representative
    <a href="/Legislators/Detail?member=G.+Ghost&ddBienniumSession=2025/2025R">Ghost Member {run}</a>
  </div>
</div>
"""


@pytest.mark.asyncio
async def test_ingest_and_endpoint(endpoint_client) -> None:
    run = uuid.uuid4().hex[:6]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid_row = await conn.fetchrow("SELECT id FROM sessions WHERE code='2025R'")
        if sid_row is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name) "
                "VALUES ($1,'2025R',2025,'regular','2025 Regular Session')",
                sid,
            )
        else:
            sid = sid_row["id"]
        cname = f"HOUSE TEST COMMITTEE {run}"
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1,$2,$3,$4,'H')",
            cid,
            sid,
            f"T{run}",
            cname,
        )
        # Two resolvable legislators; "Ghost Member" intentionally has NO
        # legislator row → must be skipped, not guessed.
        alice = uuid.uuid4()
        bob = uuid.uuid4()
        for lid, full in [(alice, f"Alice Member {run}"), (bob, f"Bob Other {run}")]:
            await conn.execute(
                "INSERT INTO legislators (id, arkleg_member_id, full_name, chamber, party) "
                "VALUES ($1,$2,$3,'house','R')",
                lid,
                f"m-{lid.hex[:8]}",
                full,
            )
    finally:
        await conn.close()

    async def list_fetcher(committee_type, param):
        return _LIST_HTML.format(run=run)

    async def roster_fetcher(code, param):
        assert code == "900"
        return _ROSTER_HTML.format(run=run)

    # ingest needs its own DB session (separate from the endpoint's request loop)
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(
        os.environ.get(
            "TEST_DATABASE_URL",
            "postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_test",
        )
    )
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as db:
        written = await ingest_committee_rosters(
            db, session_code="2025R", list_fetcher=list_fetcher, roster_fetcher=roster_fetcher
        )
    await engine.dispose()

    assert written == 2  # Alice + Bob; Ghost skipped (unresolved)

    resp = endpoint_client.get(f"/api/committees/{cid}/members")
    assert resp.status_code == 200
    body = resp.json()
    assert body["committee_id"] == str(cid)
    names = {m["full_name"]: m for m in body["members"]}
    assert set(names) == {f"Alice Member {run}", f"Bob Other {run}"}
    assert names[f"Alice Member {run}"]["role"] == "chair"
    assert body["members"][0]["role"] == "chair"  # chair sorts first


# The web list only carries this committee under type=Senate; its name spacing
# differs from the DB ("COMMITTEE-" vs "COMMITTEE - "), so it can ONLY match by
# code. The member's roster name has a middle initial the DB full_name lacks, so
# it can ONLY resolve via the surname+chamber fallback.
_SENATE_LIST_HTML = (
    '<a href="/Committees/Detail?code=410{run}&ddBienniumSession=2025/2025R">'
    "EDUCATION COMMITTEE- SENATE {run}</a>"
)

_EDU_ROSTER_HTML = """
<div role="row">
  <div aria-colindex="1" role="gridcell">Chair</div>
  <div aria-colindex="2" role="gridcell">Senate</div>
  <div aria-colindex="3" role="gridcell">Senator
    <a href="/Legislators/Detail?member=J.+Public&ddBienniumSession=2025/2025R">Jane Q. Public{run}</a>
  </div>
</div>
"""


@pytest.mark.asyncio
async def test_ingest_code_match_and_surname_fallback(endpoint_client) -> None:
    run = uuid.uuid4().hex[:6]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid_row = await conn.fetchrow("SELECT id FROM sessions WHERE code='2025R'")
        if sid_row is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name) "
                "VALUES ($1,'2025R',2025,'regular','2025 Regular Session')",
                sid,
            )
        else:
            sid = sid_row["id"]
        # DB committee name spacing differs from the web list → only the code
        # (410{run}) can match it.
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1,$2,$3,$4,'S')",
            cid,
            sid,
            f"410{run}",
            f"EDUCATION COMMITTEE - SENATE {run}",
        )
        # full_name lacks the roster's middle initial → exact miss; surname
        # (Public{run}) + chamber S must resolve it. Unique pair (run-suffixed).
        jane = uuid.uuid4()
        await conn.execute(
            "INSERT INTO legislators (id, arkleg_member_id, full_name, last_name, chamber, party) "
            "VALUES ($1,$2,$3,$4,'senate','R')",
            jane,
            f"m-{jane.hex[:8]}",
            f"Jane Public{run}",
            f"Public{run}",
        )
    finally:
        await conn.close()

    async def list_fetcher(committee_type, param):
        # Only the Senate type view lists this committee — proves every type is fetched.
        return _SENATE_LIST_HTML.format(run=run) if committee_type == "Senate" else ""

    async def roster_fetcher(code, param):
        assert code == f"410{run}"
        return _EDU_ROSTER_HTML.format(run=run)

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(
        os.environ.get(
            "TEST_DATABASE_URL",
            "postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_test",
        )
    )
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as db:
        written = await ingest_committee_rosters(
            db, session_code="2025R", list_fetcher=list_fetcher, roster_fetcher=roster_fetcher
        )
    await engine.dispose()

    assert written == 1  # matched by code; member resolved by surname+chamber

    resp = endpoint_client.get(f"/api/committees/{cid}/members")
    assert resp.status_code == 200
    members = resp.json()["members"]
    assert {m["full_name"] for m in members} == {f"Jane Public{run}"}
    assert members[0]["role"] == "chair"


# ── per-session rosters + audit log ──────────────────────────────────────


def test_parse_roster_fills_chamber_from_member_title() -> None:
    # Real ArkLeg HTML: the chamber column is filled only on the first row of
    # each chamber group, so every other member needs the "Senator" /
    # "Representative" title to get a chamber.
    members = parse_roster(_fixture("committee_roster_000_2026F.html"))
    assert len(members) >= 50
    assert all(m.chamber in ("S", "H") for m in members)
    by_name = {m.full_name: m for m in members}
    assert by_name["Bart Hester"].chamber == "S"
    assert by_name["Les Warren"].chamber == "H"


def test_parse_roster_alc_co_chairs_differ_by_session() -> None:
    # ArkLeg serves a different ALC roster per session: the 2026 fiscal
    # session has a co-chair from each chamber, the 2025 regular session one.
    def officers(name: str) -> set[tuple[str, str, str | None]]:
        return {
            (m.full_name, m.role, m.chamber)
            for m in parse_roster(_fixture(name))
            if m.role != "member"
        }

    assert officers("committee_roster_000_2026F.html") == {
        ("Justin Boyd", "co_chair", "S"),
        ("Les D. Eaves", "co_chair", "H"),
        ("Jack Ladyman", "vice_chair", "H"),
    }
    assert officers("committee_roster_000_2025R.html") == {
        ("Les D. Eaves", "co_chair", "H"),
        ("Justin Boyd", "vice_chair", "S"),
        ("Jack Ladyman", "vice_chair", "H"),
    }


def test_biennium_param() -> None:
    assert biennium_param("2025R") == "2025/2025R"
    assert biennium_param("2026F") == "2025/2026F"
    assert biennium_param("2026S1") == "2025/2026S1"
    assert biennium_param("2027R") == "2027/2027R"
    assert biennium_param("2025S2215") == "2025/2025S2215"
    assert biennium_param("interim") is None


def _row(role: str, chamber: str, title: str, name: str) -> str:
    return (
        '<div role="row">'
        f'<div aria-colindex="1" role="gridcell">{role}</div>'
        f'<div aria-colindex="2" role="gridcell">{chamber}</div>'
        f'<div aria-colindex="3" role="gridcell">{title} '
        f'<a href="/Legislators/Detail?member=x">{name}</a></div></div>'
    )


@pytest.mark.asyncio
async def test_ingest_writes_each_session_to_its_own_rows_and_audits(endpoint_client) -> None:
    run = uuid.uuid4().hex[:6]
    code = f"A{run}"
    # Run-unique special-session codes in one biennium, so other tests' real
    # session codes (2025R, 2026F) are never claimed here.
    n = uuid.uuid4().int % 10**8
    first, second = f"2025S{n}", f"2026S{n}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sids = {}
        for scode, year in [(first, 2025), (second, 2026)]:
            sids[scode] = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name) "
                "VALUES ($1,$2,$3,'extraordinary',$2)",
                sids[scode],
                scode,
                year,
            )
        cids = {}
        for scode, sid in sids.items():
            cids[scode] = uuid.uuid4()
            await conn.execute(
                "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
                "VALUES ($1,$2,$3,$4,'J')",
                cids[scode],
                sid,
                code,
                f"COUNCIL {run}",
            )
        sen, rep, gone = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        for lid, full, ch in [
            (sen, f"Sam Senator{run}", "senate"),
            (rep, f"Rita Rep{run}", "house"),
            (gone, f"Old Member{run}", "house"),
        ]:
            await conn.execute(
                "INSERT INTO legislators (id, arkleg_member_id, full_name, chamber, party) "
                "VALUES ($1,$2,$3,$4,'R')",
                lid,
                f"m-{lid.hex[:8]}",
                full,
                ch,
            )
        # A stale seat the 2026F roster no longer lists, and a stale role.
        await conn.execute(
            "INSERT INTO committee_members (committee_id, legislator_id, role, chamber) "
            "VALUES ($1,$2,'member','H'), ($1,$3,'vice_chair',NULL)",
            cids[second],
            gone,
            sen,
        )
    finally:
        await conn.close()

    rosters = {
        f"2025/{first}": _row("Co-Chair", "House", "Representative", f"Rita Rep{run}")
        + _row("Vice-Chair", "Senate", "Senator", f"Sam Senator{run}"),
        f"2025/{second}": _row("Co-Chair", "Senate", "Senator", f"Sam Senator{run}")
        + _row("Co-Chair", "House", "Representative", f"Rita Rep{run}"),
    }

    async def list_fetcher(committee_type, param):
        if committee_type != "Joint" or param not in rosters:
            return ""
        return f'<a href="/Committees/Detail?code={code}">COUNCIL {run}</a>'

    async def roster_fetcher(c, param):
        assert c == code
        return rosters[param]

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(
        os.environ.get(
            "TEST_DATABASE_URL",
            "postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_test",
        )
    )
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    for scode in (first, second):
        async with session_maker() as db:
            await ingest_committee_rosters(
                db, session_code=scode, list_fetcher=list_fetcher, roster_fetcher=roster_fetcher
            )
    # A second identical run changes nothing and logs nothing new.
    async with session_maker() as db:
        await ingest_committee_rosters(
            db, session_code=second, list_fetcher=list_fetcher, roster_fetcher=roster_fetcher
        )
    await engine.dispose()

    def roles(scode):
        resp = endpoint_client.get(f"/api/committees/{cids[scode]}/members")
        assert resp.status_code == 200
        return {(m["full_name"], m["role"], m["chamber"]) for m in resp.json()["members"]}

    assert roles(first) == {
        (f"Rita Rep{run}", "co_chair", "H"),
        (f"Sam Senator{run}", "vice_chair", "S"),
    }
    assert roles(second) == {
        (f"Sam Senator{run}", "co_chair", "S"),
        (f"Rita Rep{run}", "co_chair", "H"),
    }

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        hist = await conn.fetch(
            "SELECT legislator_id, change, old_role, new_role, old_chamber, new_chamber, "
            "source, source_url FROM committee_member_history WHERE committee_id=$1",
            cids[second],
        )
        await conn.execute("DELETE FROM sessions WHERE id = ANY($1::uuid[])", list(sids.values()))
    finally:
        await conn.close()
    got = {
        (
            r["legislator_id"],
            r["change"],
            r["old_role"],
            r["new_role"],
            r["old_chamber"],
            r["new_chamber"],
        )
        for r in hist
    }
    assert got == {
        (sen, "changed", "vice_chair", "co_chair", None, "S"),
        (rep, "added", None, "co_chair", None, "H"),
        (gone, "removed", "member", None, "H", None),
    }
    assert all(r["source"] == "arkleg_roster" for r in hist)
    assert all(f"ddBienniumSession=2025/{second}" in r["source_url"] for r in hist)


@pytest.mark.asyncio
async def test_ingest_leaves_a_session_arkleg_has_no_committees_for() -> None:
    run = uuid.uuid4().hex[:6]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        scode = f"2027S{uuid.uuid4().int % 10**8}"
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1,$2,2027,'extraordinary',$2)",
            sid,
            scode,
        )
        cid, lid = uuid.uuid4(), uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name) VALUES ($1,$2,$3,$4)",
            cid,
            sid,
            f"B{run}",
            f"FUTURE {run}",
        )
        await conn.execute(
            "INSERT INTO legislators (id, arkleg_member_id, full_name, chamber, party) "
            "VALUES ($1,$2,$3,'house','R')",
            lid,
            f"m-{lid.hex[:8]}",
            f"Kept Member{run}",
        )
        await conn.execute(
            "INSERT INTO committee_members (committee_id, legislator_id, role) VALUES ($1,$2,'member')",
            cid,
            lid,
        )
    finally:
        await conn.close()

    async def list_fetcher(committee_type, param):
        return ""  # ArkLeg lists nothing for this session (like 2027/2027R today)

    async def roster_fetcher(c, param):
        raise AssertionError("no roster should be fetched")

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(
        os.environ.get(
            "TEST_DATABASE_URL",
            "postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_test",
        )
    )
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        written = await ingest_committee_rosters(
            db, session_code=scode, list_fetcher=list_fetcher, roster_fetcher=roster_fetcher
        )
    await engine.dispose()
    assert written == 0

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        n = await conn.fetchval("SELECT count(*) FROM committee_members WHERE committee_id=$1", cid)
        h = await conn.fetchval(
            "SELECT count(*) FROM committee_member_history WHERE committee_id=$1", cid
        )
        await conn.execute("DELETE FROM sessions WHERE id=$1", sid)
    finally:
        await conn.close()
    assert (n, h) == (1, 0)
