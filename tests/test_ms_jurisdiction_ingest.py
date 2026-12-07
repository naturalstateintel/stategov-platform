"""MS beachhead — DB-level proof that the LegiScan ingester's writes land as a
second jurisdiction alongside AR, plus the /api/bills jurisdiction read filter.

Two halves, same spirit as test_jurisdiction_decouple.py:
  - the ingester's session/bill writers create MS rows that reuse an AR session
    code without colliding, and resolve to distinct ids (uses the `db` fixture +
    flush, so rows discard on close);
  - the read API can scope a bill list to one jurisdiction (committed seed +
    endpoint, same asyncpg pattern as test_bills.py).
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from datetime import UTC, datetime

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform.config import get_settings
from legtrack_platform.models import Bill, BillAction, BillVersion, Session
from legtrack_platform.workers.arkleg_ingester import (
    _refresh_bill_disposition,
    _refresh_bill_status,
    _wipe_bill_actions,
)
from legtrack_platform.workers.ms_legiscan_ingester import (
    _ensure_session_id,
    _upsert,
    bill_row,
    derive_session_row,
)
from legtrack_platform.workers.version_text_ingester import _select_pending
from tests.conftest import TEST_DB_DSN


# A far-future sentinel year so the derived "3026R" code can't collide with any
# real session another (committing) test seeds.
_SENTINEL_YEAR = 3026


async def test_ms_session_and_bill_coexist_with_ar(db: AsyncSession) -> None:
    """An MS session reusing AR's "3026R" code resolves to a distinct row, and a
    bill under each coexists — the ingester writes a real second jurisdiction.
    """
    ar = derive_session_row(
        {"session_id": 90001, "year_start": _SENTINEL_YEAR, "special": 0}, "AR"
    )
    ms = derive_session_row(
        {"session_id": 90002, "year_start": _SENTINEL_YEAR, "special": 0}, "MS"
    )
    assert ar["code"] == ms["code"] == f"{_SENTINEL_YEAR}R"

    ar_sid = await _ensure_session_id(db, ar)
    ms_sid = await _ensure_session_id(db, ms)
    assert ar_sid != ms_sid  # same code, different jurisdictions → no collision

    # Idempotent: a second ensure of the same MS session returns the same id.
    assert await _ensure_session_id(db, ms) == ms_sid

    for sid, who in ((ar_sid, "AR bill"), (ms_sid, "MS bill")):
        await _upsert(
            db,
            Bill.__table__,
            [bill_row(sid, "HB1", who)],
            index_elements=["session_id", "bill_id"],
            update_columns=["title"],
        )
    await db.flush()

    # Scope to the exact MS session this test created (a sibling test commits its
    # own HB1/MS rows, so a broad jurisdiction query would be non-hermetic).
    ms_bill = (
        await db.execute(
            select(Bill.title)
            .join(Session, Bill.session_id == Session.id)
            .where(
                Session.id == ms_sid,
                Session.jurisdiction == "MS",
                Bill.bill_id == "HB1",
            )
        )
    ).scalar_one()
    assert ms_bill == "MS bill"  # the AR "HB1" under the same code didn't bleed in


async def _seed_juris_bill(conn, *, jurisdiction, code, title) -> None:
    sid, bid = uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
        "VALUES ($1,$2,$3,$4,$5,$6)",
        sid, jurisdiction, code, 2026, "regular", f"{jurisdiction} Session",
    )
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7)",
        bid, sid, "HB1", "H", "HB", 1, title,
    )


@pytest.mark.asyncio
async def test_bills_list_filters_by_jurisdiction(endpoint_client) -> None:
    """/api/bills?jurisdiction=MS returns only MS bills; omitted defaults
    to AR (Phase A unified semantics); 'ALL' spans both."""
    marker = f"juris-{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_juris_bill(
            conn, jurisdiction="AR", code=f"AR-{marker}", title=f"AR {marker}"
        )
        await _seed_juris_bill(
            conn, jurisdiction="MS", code=f"MS-{marker}", title=f"MS {marker}"
        )
    finally:
        await conn.close()

    # No filter → AR only (safe default); 'ALL' spans both states.
    default_ar = endpoint_client.get(f"/api/bills?q={marker}")
    assert default_ar.status_code == 200, default_ar.text
    assert default_ar.json()["total"] == 1
    assert default_ar.json()["bills"][0]["title"] == f"AR {marker}"

    both = endpoint_client.get(f"/api/bills?q={marker}&jurisdiction=ALL")
    assert both.status_code == 200, both.text
    assert both.json()["total"] == 2

    ms_only = endpoint_client.get(f"/api/bills?q={marker}&jurisdiction=MS")
    assert ms_only.status_code == 200, ms_only.text
    body = ms_only.json()
    assert body["total"] == 1
    assert body["bills"][0]["title"] == f"MS {marker}"

    ar_only = endpoint_client.get(f"/api/bills?q={marker}&jurisdiction=ar")
    assert ar_only.status_code == 200, ar_only.text
    # Case-insensitive: 'ar' resolves to the AR rows.
    assert ar_only.json()["total"] == 1
    assert ar_only.json()["bills"][0]["title"] == f"AR {marker}"


@pytest.mark.asyncio
async def test_legislators_filter_by_jurisdiction(endpoint_client) -> None:
    """/api/legislators?jurisdiction=MS scopes the candidate pool (the speaker-ID
    search uses this so MS voices don't get attributed to AR legislators)."""
    marker = f"leg-{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for juris in ("AR", "MS"):
            await conn.execute(
                "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, full_name, chamber) "
                "VALUES ($1,$2,$3,$4,$5)",
                uuid.uuid4(), juris, f"{juris}-{marker}", f"{juris} {marker}", "S",
            )
    finally:
        await conn.close()

    # Omitted defaults to AR (Phase A); the media module's cross-state
    # hydration passes 'ALL' explicitly.
    default_ar = endpoint_client.get(f"/api/legislators?q={marker}")
    assert default_ar.status_code == 200, default_ar.text
    assert {r["jurisdiction"] for r in default_ar.json()} == {"AR"}

    both = endpoint_client.get(f"/api/legislators?q={marker}&jurisdiction=ALL")
    assert both.status_code == 200, both.text
    assert len(both.json()) == 2
    assert {r["jurisdiction"] for r in both.json()} == {"AR", "MS"}

    ms_only = endpoint_client.get(f"/api/legislators?q={marker}&jurisdiction=ms")
    assert ms_only.status_code == 200, ms_only.text
    rows = ms_only.json()
    assert len(rows) == 1
    assert rows[0]["jurisdiction"] == "MS" and rows[0]["full_name"] == f"MS {marker}"


# ---------------------------------------------------------------------------
# Spine Phase 1 rails — the AR poll must not touch MS data
# ---------------------------------------------------------------------------


async def _seed_state_pair(db: AsyncSession, run: str) -> tuple[Bill, Bill]:
    """One AR + one MS session/bill pair sharing a code (flush-only seed).

    The MS bill carries a status the AR keyword CASE maps to 'pending' and a
    disposition only the MS deriver would set — so any unscoped rollup is
    caught as a visible clobber.
    """
    ar_s = Session(
        jurisdiction="AR", code=f"W{run}", year=3026,
        session_type="regular", name=f"AR {run}",
    )
    ms_s = Session(
        jurisdiction="MS", code=f"W{run}", year=3026,
        session_type="regular", name=f"MS {run}",
    )
    db.add_all([ar_s, ms_s])
    await db.flush()
    ar_b = Bill(
        session_id=ar_s.id, bill_id=f"HB{run[:4]}", chamber="H",
        bill_type="HB", bill_number=1, title=f"AR bill {run}",
        status="old AR status",
    )
    ms_b = Bill(
        session_id=ms_s.id, bill_id=f"HB{run[:4]}", chamber="H",
        bill_type="HB", bill_number=1, title=f"MS bill {run}",
        status="Transmitted to Governor", disposition="enacted",
    )
    db.add_all([ar_b, ms_b])
    await db.flush()
    return ar_b, ms_b


async def test_ar_action_wipe_and_rollups_spare_ms(db: AsyncSession) -> None:
    """The AR ingester's DELETE+INSERT cycle (wipe → reinsert → status →
    disposition) must only ever touch AR rows — MS actions are UPSERTed with
    stable ids and MS status/disposition come from the MS ingester's own
    deriver. An unscoped run would wipe MS actions and clobber every MS
    disposition back to 'pending' each 15-minute poll.
    """
    run = uuid.uuid4().hex[:8]
    ar_b, ms_b = await _seed_state_pair(db, run)
    when = datetime(3026, 1, 1, tzinfo=UTC)
    db.add_all(
        [
            BillAction(
                bill_id=ar_b.id, action_date=when,
                action_description="AR stale action", sequence=0,
            ),
            BillAction(
                bill_id=ms_b.id, action_date=when,
                action_description="MS latest action", sequence=0,
            ),
        ]
    )
    await db.flush()

    # Wipe (default AR) — the MS action survives.
    await _wipe_bill_actions(db, session_ids=[ar_b.session_id])
    remaining = (
        await db.execute(
            select(BillAction.bill_id).where(
                BillAction.bill_id.in_([ar_b.id, ms_b.id])
            )
        )
    ).scalars().all()
    assert remaining == [ms_b.id]

    # Reinsert a fresh AR action (what the poll does next), then roll up.
    db.add(
        BillAction(
            bill_id=ar_b.id, action_date=when,
            action_description="Vetoed by the Governor", sequence=1,
        )
    )
    await db.flush()
    await _refresh_bill_status(db)
    await _refresh_bill_disposition(db)
    await db.refresh(ar_b)
    await db.refresh(ms_b)

    # Positive control: AR rolled up from its fresh action.
    assert ar_b.status == "Vetoed by the Governor"
    assert ar_b.disposition == "vetoed"
    # MS untouched: status NOT rewritten from its (surviving) action, and the
    # AR keyword CASE didn't reset disposition to 'pending'.
    assert ms_b.status == "Transmitted to Governor"
    assert ms_b.disposition == "enacted"


async def test_version_text_gate_excludes_ms(db: AsyncSession, monkeypatch) -> None:
    """_select_pending only offers versions from settings.version_text_jurisdictions
    (default AR-only) — keeps the extractor from storming S3 with ~12k MS
    state_link docs. Flipping the setting re-arms MS deliberately, not silently.
    """
    run = uuid.uuid4().hex[:8]
    ar_b, ms_b = await _seed_state_pair(db, run)
    ar_v = BillVersion(
        bill_id=ar_b.id, version_label="Introduced",
        pdf_url=f"https://arkleg.example/{run}.pdf",
    )
    ms_v = BillVersion(
        bill_id=ms_b.id, version_label="Introduced",
        pdf_url=f"https://legiscan.example/{run}.htm",
    )
    db.add_all([ar_v, ms_v])
    await db.flush()

    pending_ids = {row[0] for row in await _select_pending(db, 100_000)}
    assert ar_v.id in pending_ids
    assert ms_v.id not in pending_ids

    # Explicit settings flip → MS becomes eligible (the deliberate path).
    monkeypatch.setattr(
        get_settings(), "version_text_jurisdictions", ["AR", "MS"]
    )
    pending_ids = {row[0] for row in await _select_pending(db, 100_000)}
    assert {ar_v.id, ms_v.id} <= pending_ids


# ---------------------------------------------------------------------------
# Dataset-mode round trip (the backfill path)
# ---------------------------------------------------------------------------


_HB1_HISTORY = [
    {"date": "2025-01-07", "action": "Introduced", "chamber": "H"},
    {"date": "2025-01-07", "action": "Referred", "chamber": "H"},
    {"date": "2025-03-02", "action": "Approved by Governor"},
]


def _dataset_zip(
    base: int, hb1_hash: str, hb1_history: list | None = None
) -> zipfile.ZipFile:
    """A 2-person / 2-bill / 1-roll-call MS dataset fixture.

    HB1: enacted (status 4), 3 history entries incl. a same-day pair, primary +
    cosponsor, one text. SB2: died in committee (status 1 + sine_die + the MS
    deadline action text), no sponsors/texts. `hb1_history` overrides HB1's
    history (the prune test feeds a shortened list).
    """
    p1, p2 = base + 111, base + 222
    files = {
        f"MS/sentinel/people/{p1}.json": {
            "person": {
                "people_id": p1, "name": "Ann Alpha", "first_name": "Ann",
                "last_name": "Alpha", "party": "R", "role": "Rep", "district": "HD-1",
            }
        },
        f"MS/sentinel/people/{p2}.json": {
            "person": {
                "people_id": p2, "name": "Bob Beta", "first_name": "Bob",
                "last_name": "Beta", "party": "D", "role": "Sen", "district": "SD-2",
            }
        },
        "MS/sentinel/bill/HB1.json": {
            "bill": {
                "bill_id": base + 1, "bill_number": "HB1", "title": "Enacted bill",
                "status": 4, "change_hash": hb1_hash,
                "session": {"sine_die": 1},
                "history": hb1_history if hb1_history is not None else _HB1_HISTORY,
                "sponsors": [
                    {"people_id": p1, "sponsor_type_id": 1},
                    {"people_id": p2, "sponsor_type_id": 2},
                ],
                "texts": [
                    {
                        "doc_id": base + 51, "type": "Introduced",
                        "date": "2025-01-07",
                        "state_link": "https://billstatus.ls.state.ms.us/x.htm",
                    }
                ],
            }
        },
        "MS/sentinel/bill/SB2.json": {
            "bill": {
                "bill_id": base + 2, "bill_number": "SB2", "title": "Dead bill",
                "status": 1, "change_hash": "sb2-h1",
                "session": {"sine_die": 1},
                "history": [
                    {"date": "2025-01-08", "action": "Died In Committee", "chamber": "S"},
                ],
                "sponsors": [],
                "texts": [],
            }
        },
        f"MS/sentinel/vote/{base + 7}.json": {
            "roll_call": {
                "roll_call_id": base + 7, "bill_id": base + 1,
                "date": "2025-02-05", "desc": "Passed", "chamber": "H",
                "yea": 1, "nay": 1, "nv": 0, "absent": 0, "total": 2, "passed": 1,
                "votes": [
                    {"people_id": p1, "vote_id": 1},
                    {"people_id": p2, "vote_id": 2},
                ],
            }
        },
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, payload in files.items():
            zf.writestr(name, json.dumps(payload))
    buf.seek(0)
    return zipfile.ZipFile(buf)


async def test_dataset_ingest_round_trip_idempotent_and_stable(monkeypatch) -> None:
    """The dataset path end-to-end against the test DB: full-fidelity rows
    land; an unchanged re-run is a no-op (hash watermarks); a CHANGED re-run
    UPSERTs bill_actions in place — row UUIDs must survive, because the
    action_added alert dedupes on the row UUID and churned UUIDs would re-emit
    a tracked bill's whole history every weekly dataset pull.
    """
    from sqlalchemy import text as sa_text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import legtrack_platform.db as dbmod
    from legtrack_platform.models import BillSponsor, LegislatorVote, RollCallVote
    from legtrack_platform.workers.ms_legiscan_ingester import _ingest_dataset_zip

    test_db_url = TEST_DB_DSN.replace("postgresql://", "postgresql+asyncpg://")
    base = 900_000 + (uuid.uuid4().int % 90_000)
    # Randomized far-future year: a FIXED natural key ('MS','3027R') would be
    # shared by interrupted/concurrent runs against the never-wiped :5433 DB
    # (the session row survives a SIGKILLed finally and collides on re-run).
    year = 3100 + (uuid.uuid4().int % 800)
    engine = create_async_engine(test_db_url, future=True)
    monkeypatch.setattr(
        dbmod, "_sessionmaker", async_sessionmaker(engine, expire_on_commit=False)
    )
    sm = async_sessionmaker(engine, expire_on_commit=False)

    async with sm() as db:
        row = derive_session_row(
            {"session_id": base, "year_start": year, "special": 0}, "MS"
        )
        our_session_id = await _ensure_session_id(db, row)
        await db.commit()

    try:
        # --- First run: the backfill ---------------------------------------
        counters = await _ingest_dataset_zip(
            _dataset_zip(base, "hb1-h1"),
            our_session_id=our_session_id,
            session_code=row["code"],
            legiscan_session_id=base,
            jurisdiction="MS",
        )
        assert counters["people"] == 2
        assert counters["bills_written"] == 2
        assert counters["actions_written"] == 4
        assert counters["sponsors_written"] == 2
        assert counters["versions_written"] == 1
        assert counters["votes_inserted"] == 1
        assert counters["member_votes"] == 2

        async with sm() as db:
            bills = {
                b.bill_id: b
                for b in (
                    (await db.execute(
                        select(Bill).where(Bill.session_id == our_session_id)
                    )).scalars().all()
                )
            }
            assert bills["HB1"].disposition == "enacted"
            assert bills["HB1"].status == "Approved by Governor"
            assert bills["HB1"].introduced_date == datetime(2025, 1, 7).date()
            assert bills["SB2"].disposition == "died_in_committee"

            action_ids = {
                (a.action_date, a.sequence): a.id
                for a in (
                    (await db.execute(
                        select(BillAction).where(
                            BillAction.bill_id == bills["HB1"].id
                        )
                    )).scalars().all()
                )
            }
            assert len(action_ids) == 3
            assert all(
                a.arkleg_rcs is None
                for a in (
                    (await db.execute(
                        select(BillAction).where(
                            BillAction.bill_id == bills["HB1"].id
                        )
                    )).scalars().all()
                )
            )

            sponsor_types = sorted(
                (await db.execute(
                    select(BillSponsor.sponsor_type).where(
                        BillSponsor.bill_id == bills["HB1"].id
                    )
                )).scalars().all()
            )
            assert sponsor_types == ["cosponsor", "primary"]

            rc = (
                await db.execute(
                    select(RollCallVote).where(
                        RollCallVote.bill_id == bills["HB1"].id
                    )
                )
            ).scalar_one()
            assert rc.arkleg_rcs == str(base + 7)
            assert rc.source_url.endswith(f"/HB1/id/{base + 7}")
            positions = sorted(
                (await db.execute(
                    select(LegislatorVote.position).where(
                        LegislatorVote.vote_id == rc.id
                    )
                )).scalars().all()
            )
            assert positions == ["N", "Y"]

        # --- Unchanged re-run: watermark no-op ------------------------------
        counters = await _ingest_dataset_zip(
            _dataset_zip(base, "hb1-h1"),
            our_session_id=our_session_id,
            session_code=row["code"],
            legiscan_session_id=base,
            jurisdiction="MS",
        )
        assert counters["bills_unchanged"] == 2
        assert counters["bills_written"] == 0
        assert counters["votes_inserted"] == 0  # header on-conflict no-op

        # --- Changed re-run with a CORRECTED (shortened) history -------------
        # LegiScan drops the same-day "Referred" entry. The upsert must keep
        # the surviving rows' UUIDs (the alert-flood guard) and the prune must
        # remove exactly the vanished (date, seq) key — deleting the prune
        # block, or regressing to DELETE+INSERT, each fails a line below.
        counters = await _ingest_dataset_zip(
            _dataset_zip(
                base, "hb1-h2", hb1_history=[_HB1_HISTORY[0], _HB1_HISTORY[2]]
            ),
            our_session_id=our_session_id,
            session_code=row["code"],
            legiscan_session_id=base,
            jurisdiction="MS",
        )
        assert counters["bills_written"] == 1  # only HB1's hash moved
        assert counters["actions_written"] == 2
        assert counters["votes_inserted"] == 0

        async with sm() as db:
            hb1 = (
                await db.execute(
                    select(Bill).where(
                        Bill.session_id == our_session_id, Bill.bill_id == "HB1"
                    )
                )
            ).scalar_one()
            after = {
                (a.action_date, a.sequence): a.id
                for a in (
                    (await db.execute(
                        select(BillAction).where(BillAction.bill_id == hb1.id)
                    )).scalars().all()
                )
            }
            # The dropped same-day entry was seq 1 of the Jan 7 pair; the
            # Jan 7 seq-0 and Mar 2 seq-0 rows survive with their ORIGINAL
            # UUIDs.
            assert len(after) == 2
            dropped = next(k for k in action_ids if k[1] == 1)
            assert dropped not in after
            assert after == {k: v for k, v in action_ids.items() if k != dropped}
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                sa_text(
                    "DELETE FROM legiscan_bill_sync WHERE legiscan_session_id = :s"
                ),
                {"s": base},
            )
            await conn.execute(
                sa_text("DELETE FROM sessions WHERE id = :s"),
                {"s": our_session_id},
            )
            await conn.execute(
                sa_text(
                    "DELETE FROM legislators WHERE jurisdiction = 'MS' "
                    "AND arkleg_member_id IN (:a, :b)"
                ),
                {"a": str(base + 111), "b": str(base + 222)},
            )
        await engine.dispose()


async def test_dataset_poll_watermark_only_advances_after_clean_ingest(
    monkeypatch,
) -> None:
    """_dataset_poll_body's session-level gates: the LegiscanDatasetSync
    watermark must NOT advance when the ingest raises (a partial failure
    re-pulls next cycle — advancing it first would permanently skip the
    session's data), and a matching hash must skip the getDataset pull."""
    from sqlalchemy import text as sa_text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import legtrack_platform.db as dbmod
    from legtrack_platform.models import LegiscanDatasetSync
    from legtrack_platform.workers import ms_legiscan_ingester as ing

    test_db_url = TEST_DB_DSN.replace("postgresql://", "postgresql+asyncpg://")
    base = 800_000 + (uuid.uuid4().int % 90_000)
    year = 3100 + (uuid.uuid4().int % 800)
    engine = create_async_engine(test_db_url, future=True)
    monkeypatch.setattr(
        dbmod, "_sessionmaker", async_sessionmaker(engine, expire_on_commit=False)
    )
    sm = async_sessionmaker(engine, expire_on_commit=False)

    entry = {
        "session_id": base, "year_start": year, "special": 0,
        "dataset_hash": "h1", "dataset_date": "2026-06-01", "access_key": "ak",
    }

    async def _fake_list(client, key, state):
        return [entry]

    buf = io.BytesIO()
    zipfile.ZipFile(buf, "w").close()  # valid empty ZIP
    pulls: list[int] = []

    async def _fake_dataset(client, key, sid, ak):
        pulls.append(sid)
        return buf.getvalue()

    monkeypatch.setattr(ing, "_get_dataset_list", _fake_list)
    monkeypatch.setattr(ing, "_get_dataset", _fake_dataset)

    async def _boom(*a, **k):
        raise RuntimeError("mid-ingest crash")

    monkeypatch.setattr(ing, "_ingest_dataset_zip", _boom)

    try:
        with pytest.raises(RuntimeError, match="mid-ingest crash"):
            await ing._dataset_poll_body("k", "MS", year)
        async with sm() as db:
            sid = (
                await db.execute(
                    select(Session.id).where(
                        Session.jurisdiction == "MS", Session.code == f"{year}R"
                    )
                )
            ).scalar_one()
            wm = (
                await db.execute(
                    select(LegiscanDatasetSync).where(
                        LegiscanDatasetSync.session_id == sid
                    )
                )
            ).scalar_one_or_none()
            assert wm is None  # crash → no watermark → re-pull next cycle

        async def _ok(*a, **k):
            return {}

        monkeypatch.setattr(ing, "_ingest_dataset_zip", _ok)
        await ing._dataset_poll_body("k", "MS", year)
        async with sm() as db:
            wm = (
                await db.execute(
                    select(LegiscanDatasetSync).where(
                        LegiscanDatasetSync.session_id == sid
                    )
                )
            ).scalar_one()
            assert wm.dataset_hash == "h1"
        assert pulls == [base, base]  # one pull per attempted ingest

        # Hash match → the whole session is skipped without a getDataset.
        await ing._dataset_poll_body("k", "MS", year)
        assert pulls == [base, base]
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                sa_text(
                    "DELETE FROM sessions WHERE jurisdiction = 'MS' AND code = :c"
                ),
                {"c": f"{year}R"},
            )
        await engine.dispose()


async def test_dataset_poll_respects_kill_switch(monkeypatch) -> None:
    """MS_INGEST_ENABLED=false (the default) must stop BOTH poll paths cold —
    a premature Railway service or a copy-pasted manual run fires the full
    backfill otherwise."""
    from types import SimpleNamespace

    from legtrack_platform.workers import ms_legiscan_ingester as ing

    monkeypatch.setattr(
        ing,
        "get_settings",
        lambda: SimpleNamespace(
            legiscan_api_key="k",
            ms_ingest_enabled=False,
            ms_ingest_mode="dataset",
            ms_dataset_year_floor=2025,
        ),
    )

    async def _must_not_run(*a, **k):
        raise AssertionError("kill-switch bypassed")

    monkeypatch.setattr(ing, "_dataset_poll_body", _must_not_run)
    monkeypatch.setattr(ing, "_poll_body", _must_not_run)

    await ing.poll_once_dataset()
    await ing.poll_once_masterlist()
    await ing.poll_once()  # dispatcher routes into the same guards


async def test_poll_once_dispatches_on_mode(monkeypatch) -> None:
    from types import SimpleNamespace

    from legtrack_platform.workers import ms_legiscan_ingester as ing

    calls: list[str] = []

    async def _dataset(jurisdiction="MS"):
        calls.append("dataset")

    async def _masterlist(jurisdiction="MS"):
        calls.append("masterlist")

    monkeypatch.setattr(ing, "poll_once_dataset", _dataset)
    monkeypatch.setattr(ing, "poll_once_masterlist", _masterlist)

    for mode in ("dataset", "masterlist"):
        monkeypatch.setattr(
            ing,
            "get_settings",
            lambda mode=mode: SimpleNamespace(
                legiscan_api_key="k",
                ms_ingest_enabled=True,
                ms_ingest_mode=mode,
                ms_dataset_year_floor=2025,
            ),
        )
        await ing.poll_once()
    assert calls == ["dataset", "masterlist"]
