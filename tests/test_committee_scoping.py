"""Session/date scoping on GET /api/committees/{committee_id}/members.

One test per row of story 1.1's I/O matrix. Everything is seeded via raw
asyncpg and read back through the ``endpoint_client`` fixture, mirroring
``test_committee_roster.py``.

Unlike that module these tests clean up after themselves: the shared test DB
accumulates rows across runs and has already produced collision flakes. Each
test deletes its seeded sessions (which cascades to committees and their
members) and its seeded legislators.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
import subprocess
import sys
import uuid
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

# One source of truth with conftest / _baseline_client: the seeder must never
# write to a different database than the endpoint under test reads.
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_test",
)
TEST_DB_DSN = TEST_DB_URL.replace("postgresql+asyncpg://", "postgresql://")

# Windows deliberately do not overlap and are real AR-shaped session spans.
S2023 = (dt.date(2023, 1, 9), dt.date(2023, 4, 7))
S2025 = (dt.date(2025, 1, 13), dt.date(2025, 4, 16))

BASELINE_REV = "c5cf164"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_COMMITTEES_PATH = "apps/platform-api/src/legtrack_platform/api/committees.py"


class Seeded:
    """Ids handed back by :func:`_seed`, plus the shared arkleg code."""

    def __init__(self, code: str) -> None:
        self.code = code
        self.session_ids: list[uuid.UUID] = []
        self.session_codes: list[str] = []
        self.committee_ids: list[uuid.UUID] = []
        self.legislator_ids: list[uuid.UUID] = []


async def _seed(
    conn: asyncpg.Connection, run: str, specs: list[dict], seeded: Seeded
) -> Seeded:
    """Seed one session + one committee per spec, all sharing one arkleg code.

    Each spec: ``{"code", "start", "end", "jurisdiction"?, "members": [(name, role)]}``.
    Committee ``created_at`` increases with list order, so the LAST spec is the
    one today's unscoped ``created_at DESC`` branch picks.

    `seeded` is supplied by the caller and mutated in place so that ids are
    registered for teardown even if this function raises partway through.
    """
    base = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    for i, spec in enumerate(specs):
        sid = uuid.uuid4()
        code = f"{spec['code']}{run}"
        await conn.execute(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name,"
            " start_date, end_date) VALUES ($1,$2,$3,$4,'regular',$5,$6,$7)",
            sid,
            spec.get("jurisdiction", "AR"),
            code,
            spec["start"].year if spec["start"] else 2026,
            f"Session {code}",
            spec["start"],
            spec["end"],
        )
        seeded.session_ids.append(sid)
        seeded.session_codes.append(code)

        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name,"
            " chamber, created_at) VALUES ($1,$2,$3,$4,'H',$5)",
            cid,
            sid,
            seeded.code,
            f"HOUSE SCOPING COMMITTEE {run}",
            base + dt.timedelta(days=i),
        )
        seeded.committee_ids.append(cid)

        for name, role in spec.get("members", []):
            lid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO legislators (id, arkleg_member_id, full_name, chamber,"
                " party) VALUES ($1,$2,$3,'house','R')",
                lid,
                f"m-{lid.hex[:8]}",
                f"{name} {run}",
            )
            seeded.legislator_ids.append(lid)
            await conn.execute(
                "INSERT INTO committee_members (id, committee_id, legislator_id, role,"
                " chamber) VALUES ($1,$2,$3,$4,'H')",
                uuid.uuid4(),
                cid,
                lid,
                role,
            )
    return seeded


async def _cleanup(conn: asyncpg.Connection, seeded: Seeded) -> None:
    # Sessions cascade to committees, which cascade to committee_members.
    await conn.execute("DELETE FROM sessions WHERE id = ANY($1)", seeded.session_ids)
    await conn.execute(
        "DELETE FROM legislators WHERE id = ANY($1)", seeded.legislator_ids
    )


@pytest_asyncio.fixture
async def seeder():
    """Seed rows for one test and delete them afterwards, always."""
    made: list[Seeded] = []

    async def _make(specs: list[dict]) -> Seeded:
        run = uuid.uuid4().hex[:6]
        conn = await asyncpg.connect(TEST_DB_DSN)
        # Registered BEFORE seeding: a _seed that raises partway has already
        # inserted rows, and those are exactly the ones that would leak.
        seeded = Seeded(f"C{run}")
        made.append(seeded)
        try:
            await _seed(conn, run, specs, seeded)
        finally:
            await conn.close()
        return seeded

    yield _make

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for seeded in made:
            # One failing delete must not strand the rest.
            try:
                await _cleanup(conn, seeded)
            except Exception as exc:  # teardown must not mask the real failure
                print(f"cleanup failed for {seeded.code}: {exc}")
    finally:
        await conn.close()


def _two_sessions() -> list[dict]:
    return [
        {
            "code": "S23-",
            "start": S2023[0],
            "end": S2023[1],
            "members": [("Chair Twentythree", "chair"), ("Member Alpha", "member")],
        },
        {
            "code": "S25-",
            "start": S2025[0],
            "end": S2025[1],
            "members": [("Chair Twentyfive", "chair"), ("Member Beta", "member")],
        },
    ]


def _names(body: dict) -> set[str]:
    return {m["full_name"] for m in body["members"]}


# ── unscoped: today's behaviour, untouched ───────────────────────────────


@pytest.mark.asyncio
async def test_unscoped_arkleg_code_returns_newest_row(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(f"/api/committees/{s.code}/members")
    assert resp.status_code == 200
    body = resp.json()
    assert body["committee_id"] == str(s.committee_ids[1])
    assert body["session_code"] == s.session_codes[1]
    assert any(n.startswith("Chair Twentyfive") for n in _names(body))


@pytest.mark.asyncio
async def test_unscoped_uuid_returns_that_row(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(f"/api/committees/{s.committee_ids[0]}/members")
    assert resp.status_code == 200
    body = resp.json()
    assert body["committee_id"] == str(s.committee_ids[0])
    assert body["session_id"] == str(s.session_ids[0])
    assert any(n.startswith("Chair Twentythree") for n in _names(body))


@pytest.mark.asyncio
async def test_unscoped_response_matches_pre_change_code(
    endpoint_client, seeder
) -> None:
    """Backward compatibility, proven against the actual pre-change source.

    The baseline revision's ``committees.py`` is loaded from git into the live
    package namespace and mounted on a throwaway app, so this compares the real
    old handler's payload — not a re-implementation of it. The two additive
    provenance fields are the only permitted difference.
    """
    old = _load_baseline_module()
    if old is None:
        pytest.skip(
            f"baseline revision {BASELINE_REV} not available from git — story "
            "1.1's backward-compatibility criterion went UNVERIFIED in this run "
            "(shallow clone or rewritten history)"
        )
    s = await seeder(_two_sessions())

    old_client = _baseline_client(old)
    for target in (s.code, str(s.committee_ids[0]), str(s.committee_ids[1])):
        new_body = endpoint_client.get(f"/api/committees/{target}/members").json()
        old_resp = old_client.get(f"/api/committees/{target}/members")
        assert old_resp.status_code == 200
        assert set(new_body) - set(old_resp.json()) == {"session_id", "session_code"}
        stripped = {
            k: v
            for k, v in new_body.items()
            if k not in {"session_id", "session_code"}
        }
        assert stripped == old_resp.json()


def _load_baseline_module():
    """Exec the baseline revision's committees.py inside the live package."""
    name = f"legtrack_platform.api._committees_{BASELINE_REV}"
    if name in sys.modules:
        return sys.modules[name]
    try:
        src = subprocess.run(
            ["git", "show", f"{BASELINE_REV}:{_COMMITTEES_PATH}"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    spec = importlib.util.spec_from_loader(name, loader=None)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "legtrack_platform.api"
    sys.modules[name] = module
    try:
        exec(compile(src, f"<{BASELINE_REV} committees.py>", "exec"), module.__dict__)
    except Exception:
        # Never leave a half-initialised module cached for the next caller.
        sys.modules.pop(name, None)
        raise
    return module


def _baseline_client(old):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from legtrack_platform.db import get_session

    async def _override_session():
        engine = create_async_engine(TEST_DB_URL, future=True)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with maker() as sess:
                yield sess
        finally:
            await engine.dispose()

    shadow = FastAPI()
    shadow.include_router(old.router, prefix="/api")
    shadow.dependency_overrides[get_session] = _override_session
    return TestClient(shadow)


# ── session_code selector ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_session_code_selects_that_session(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members",
        params={"session_code": s.session_codes[0]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["committee_id"] == str(s.committee_ids[0])
    assert body["session_code"] == s.session_codes[0]
    assert any(n.startswith("Chair Twentythree") for n in _names(body))


@pytest.mark.asyncio
async def test_unknown_session_code_404s(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"session_code": "1999R-nope"}
    )
    assert resp.status_code == 404
    assert "1999R-nope" in resp.json()["detail"]
    assert "No session" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_scoped_wrong_jurisdiction_404s(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members",
        params={"session_code": s.session_codes[0], "jurisdiction": "MS"},
    )
    assert resp.status_code == 404
    assert "MS" in resp.json()["detail"]


# ── as_of selector ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_as_of_inside_window_selects_that_session(
    endpoint_client, seeder
) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"as_of": "2023-03-01"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["committee_id"] == str(s.committee_ids[0])
    assert body["session_code"] == s.session_codes[0]
    assert body["session_id"] == str(s.session_ids[0])
    assert any(n.startswith("Chair Twentythree") for n in _names(body))


@pytest.mark.asyncio
async def test_as_of_outside_every_window_404s(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"as_of": "2024-06-01"}
    )
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert "not in force" in detail
    assert "2024-06-01" in detail


@pytest.mark.asyncio
async def test_as_of_null_bounded_session_never_matches(
    endpoint_client, seeder
) -> None:
    s = await seeder(
        [
            {
                "code": "SNULL-",
                "start": dt.date(2023, 1, 9),
                "end": None,
                "members": [("Chair Openended", "chair")],
            }
        ]
    )
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"as_of": "2023-03-01"}
    )
    assert resp.status_code == 404
    assert "not in force" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_as_of_overlapping_sessions_is_ambiguous(endpoint_client, seeder) -> None:
    s = await seeder(
        [
            {
                "code": "SREG-",
                "start": dt.date(2023, 1, 9),
                "end": dt.date(2023, 4, 7),
                "members": [("Chair Regular", "chair")],
            },
            {
                "code": "SFIS-",
                "start": dt.date(2023, 2, 1),
                "end": dt.date(2023, 3, 15),
                "members": [("Chair Fiscal", "chair")],
            },
        ]
    )
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"as_of": "2023-03-01"}
    )
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert "Ambiguous" in detail
    # "2" alone would also match the dates in the message; assert the count.
    assert "2 committee" in detail


# ── both selectors together ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_session_code_and_as_of_agree(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members",
        params={"session_code": s.session_codes[0], "as_of": "2023-03-01"},
    )
    assert resp.status_code == 200
    assert resp.json()["committee_id"] == str(s.committee_ids[0])


@pytest.mark.asyncio
async def test_session_code_and_as_of_disagree_404s(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members",
        params={"session_code": s.session_codes[0], "as_of": "2025-02-01"},
    )
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert "Conflicting scope" in detail
    assert s.session_codes[0] in detail
    assert "2025-02-01" in detail


# ── UUID + scope, unknown code, empty roster ─────────────────────────────


@pytest.mark.asyncio
async def test_uuid_with_non_matching_scope_404s(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(
        f"/api/committees/{s.committee_ids[1]}/members",
        params={"session_code": s.session_codes[0]},
    )
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert "not in force" in detail
    assert s.session_codes[0] in detail


@pytest.mark.asyncio
async def test_uuid_with_as_of_outside_its_window_404s(endpoint_client, seeder) -> None:
    s = await seeder(_two_sessions())
    resp = endpoint_client.get(
        f"/api/committees/{s.committee_ids[0]}/members",
        params={"as_of": "2025-02-01"},
    )
    assert resp.status_code == 404
    assert "not in force" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_unknown_committee_404s_the_same_scoped_or_not(
    endpoint_client, seeder
) -> None:
    s = await seeder(_two_sessions())
    missing = f"NOPE{uuid.uuid4().hex[:6]}"
    for params in ({}, {"session_code": s.session_codes[0]}, {"as_of": "2023-03-01"}):
        resp = endpoint_client.get(
            f"/api/committees/{missing}/members", params=params
        )
        assert resp.status_code == 404
        assert resp.json()["detail"] == f"Committee {missing} not found"


@pytest.mark.asyncio
async def test_in_force_committee_with_empty_roster_is_200(
    endpoint_client, seeder
) -> None:
    s = await seeder(
        [
            {
                "code": "SEMPTY-",
                "start": S2023[0],
                "end": S2023[1],
                "members": [],
            }
        ]
    )
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"as_of": "2023-03-01"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["members"] == []
    assert body["session_code"] == s.session_codes[0]


# ── jurisdiction is honoured, never silently discarded ───────────────────


def _ar_then_ms() -> list[dict]:
    """One arkleg code in an AR session and an MS session sharing a code stem.

    The MS row is seeded last, so today's unscoped `created_at DESC` branch
    picks it — which is what makes a discarded jurisdiction filter visible.
    """
    return [
        {
            "code": "SJUR-",
            "start": S2023[0],
            "end": S2023[1],
            "jurisdiction": "AR",
            "members": [("Chair Arkansas", "chair")],
        },
        {
            "code": "SJUR-",
            "start": S2023[0],
            "end": S2023[1],
            "jurisdiction": "MS",
            "members": [("Chair Mississippi", "chair")],
        },
    ]


@pytest.mark.asyncio
async def test_jurisdiction_alone_is_applied_not_discarded(
    endpoint_client, seeder
) -> None:
    s = await seeder(_ar_then_ms())
    # Unscoped: newest row wins, i.e. the MS one. Legacy behaviour, unchanged.
    newest = endpoint_client.get(f"/api/committees/{s.code}/members").json()
    assert newest["members"][0]["full_name"].startswith("Chair Mississippi")

    # jurisdiction on its own must narrow it rather than being ignored.
    scoped = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"jurisdiction": "AR"}
    )
    assert scoped.status_code == 200
    assert scoped.json()["members"][0]["full_name"].startswith("Chair Arkansas")


@pytest.mark.asyncio
async def test_blank_jurisdiction_is_absent(endpoint_client, seeder) -> None:
    s = await seeder(_ar_then_ms())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"jurisdiction": ""}
    )
    assert resp.status_code == 200
    assert resp.json()["members"][0]["full_name"].startswith("Chair Mississippi")


@pytest.mark.asyncio
async def test_blank_session_code_is_absent_not_a_selector(
    endpoint_client, seeder
) -> None:
    s = await seeder(_two_sessions())
    blank = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"session_code": "   "}
    )
    assert blank.status_code == 200
    assert blank.json() == endpoint_client.get(
        f"/api/committees/{s.code}/members"
    ).json()


@pytest.mark.asyncio
async def test_uuid_is_not_rejected_by_the_defaulted_jurisdiction(
    endpoint_client, seeder
) -> None:
    """A UUID names one row; a jurisdiction the caller never typed must not 404 it."""
    s = await seeder(_ar_then_ms())
    ms_committee = s.committee_ids[1]
    resp = endpoint_client.get(
        f"/api/committees/{ms_committee}/members", params={"as_of": "2023-03-01"}
    )
    assert resp.status_code == 200
    assert resp.json()["members"][0]["full_name"].startswith("Chair Mississippi")

    # Explicitly asking for AR still 404s that row, with the reason named.
    denied = endpoint_client.get(
        f"/api/committees/{ms_committee}/members",
        params={"as_of": "2023-03-01", "jurisdiction": "AR"},
    )
    assert denied.status_code == 404
    assert "jurisdiction MS" in denied.json()["detail"]


@pytest.mark.asyncio
async def test_session_code_ambiguous_across_jurisdictions_under_all(
    endpoint_client, seeder
) -> None:
    """`jurisdiction=ALL` is the only way one session code matches twice."""
    s = await seeder(_ar_then_ms())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members",
        params={"session_code": s.session_codes[0], "jurisdiction": "ALL"},
    )
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert "Ambiguous session" in detail
    assert "2 sessions" in detail


@pytest.mark.asyncio
async def test_as_of_ambiguous_across_jurisdictions_under_all(
    endpoint_client, seeder
) -> None:
    """The cross-state half of the ambiguity guard: two states, one date."""
    s = await seeder(_ar_then_ms())
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members",
        params={"as_of": "2023-03-01", "jurisdiction": "ALL"},
    )
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert "Ambiguous roster" in detail
    assert "2 committee" in detail
    # The sentinel that made cross-state matching possible has to be visible,
    # or the message reads as if the date alone were ambiguous.
    assert "jurisdiction=ALL" in detail


@pytest.mark.asyncio
async def test_as_of_on_a_shared_boundary_day_is_ambiguous(
    endpoint_client, seeder
) -> None:
    """Both bounds are inclusive, so an abutting session pair overlaps for a
    day. That is an ambiguity, not a tiebreak — AR really does call special
    sessions inside a recessed regular session."""
    boundary = dt.date(2023, 5, 1)
    s = await seeder(
        [
            {
                "code": "SB1-",
                "start": dt.date(2023, 1, 9),
                "end": boundary,
                "members": [("Chair Regular", "chair")],
            },
            {
                "code": "SB2-",
                "start": boundary,
                "end": dt.date(2023, 5, 30),
                "members": [("Chair Special", "chair")],
            },
        ]
    )
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"as_of": boundary.isoformat()}
    )
    assert resp.status_code == 404
    assert "Ambiguous roster" in resp.json()["detail"]

    # A day either side of the boundary is unambiguous.
    before = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"as_of": "2023-04-30"}
    )
    assert before.status_code == 200
    assert before.json()["members"][0]["full_name"].startswith("Chair Regular")
    after = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"as_of": "2023-05-02"}
    )
    assert after.status_code == 200
    assert after.json()["members"][0]["full_name"].startswith("Chair Special")


@pytest.mark.asyncio
async def test_defaulted_jurisdiction_is_named_in_the_as_of_404(
    endpoint_client, seeder
) -> None:
    """An MS session brackets the date, but the defaulted AR filtered it out.
    Blaming the date bounds for a filter the caller never typed is a lie."""
    s = await seeder(_ar_then_ms()[1:])  # MS only
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"as_of": "2023-03-01"}
    )
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert "jurisdiction=AR" in detail

    # Naming the state it does live in serves the roster.
    ok = endpoint_client.get(
        f"/api/committees/{s.code}/members",
        params={"as_of": "2023-03-01", "jurisdiction": "MS"},
    )
    assert ok.status_code == 200
    assert ok.json()["members"][0]["full_name"].startswith("Chair Mississippi")


@pytest.mark.asyncio
async def test_jurisdiction_alone_with_no_row_names_the_filter(
    endpoint_client, seeder
) -> None:
    s = await seeder(_ar_then_ms()[:1])  # AR only
    resp = endpoint_client.get(
        f"/api/committees/{s.code}/members", params={"jurisdiction": "MS"}
    )
    assert resp.status_code == 404
    assert "jurisdiction MS" in resp.json()["detail"]
