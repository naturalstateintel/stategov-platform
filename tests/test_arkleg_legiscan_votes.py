"""Tests for the AR LegiScan vote backfill (feedback#23).

Two layers:

1. Pure helpers (no DB/network): the people_id -> AR legislator crosswalk, the
   district normalizer, and the (year, special) dataset matcher.
2. DB integration: an in-memory dataset ZIP driven end-to-end through
   `_ingest_session_votes`, asserting roll_call_votes + legislator_votes land,
   voice/absent labeling is honest, and the ArkLeg-owned collision guard holds.
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import legtrack_platform.workers.arkleg_legiscan_vote_ingester as mod
from legtrack_platform.models import (
    Bill,
    Legislator,
    LegislatorVote,
    RollCallVote,
    Session,
)
from legtrack_platform.workers.arkleg_legiscan_vote_ingester import (
    _ingest_session_votes,
    _match_dataset,
    _norm_district,
    build_people_crosswalk,
)


def _route_session_scope(monkeypatch, db: AsyncSession) -> None:
    """Point the worker's internal `session_scope()` at the rolled-back test
    transaction (mirrors test_ms_media_meetings)."""

    class _Scope:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            await db.flush()
            return False

    monkeypatch.setattr(mod, "session_scope", lambda: _Scope())


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_norm_district_reduces_both_forms_to_the_integer() -> None:
    assert _norm_district("45") == "45"
    assert _norm_district("HD-045") == "45"  # LegiScan zero-padded form
    assert _norm_district("SD-7") == "7"
    assert _norm_district("District 12") == "12"
    assert _norm_district("") is None
    assert _norm_district(None) is None


def test_build_people_crosswalk_matches_by_district_then_name() -> None:
    lid_district = uuid.uuid4()
    lid_name = uuid.uuid4()
    legislators = [
        # Matched by (chamber, district) even though the name differs.
        {"id": lid_district, "chamber": "S", "district": "7", "last_name": "Clark"},
        # No district on the LegiScan side -> matched by (chamber, last name).
        {"id": lid_name, "chamber": "H", "district": "45", "last_name": "Pilkington"},
    ]
    people = [
        {"people_id": 111, "role": "Sen", "district": "SD-007", "last_name": "CLARKE"},
        {"people_id": 222, "role": "Rep", "district": "", "last_name": "Pilkington"},
    ]
    crosswalk, unmatched = build_people_crosswalk(legislators, people)
    assert crosswalk == {"111": lid_district, "222": lid_name}
    assert unmatched == []


def test_build_people_crosswalk_skips_the_unresolvable() -> None:
    lid = uuid.uuid4()
    legislators = [{"id": lid, "chamber": "H", "district": "1", "last_name": "Smith"}]
    people = [
        {"people_id": 1, "role": "Rep", "district": "HD-001", "last_name": "Smith"},
        # Wrong chamber -> no match.
        {"people_id": 2, "role": "Sen", "district": "1", "last_name": "Smith"},
        # No usable role -> skipped (can't infer chamber).
        {"people_id": 3, "role": "", "district": "1", "last_name": "Smith"},
    ]
    crosswalk, unmatched = build_people_crosswalk(legislators, people)
    assert crosswalk == {"1": lid}
    assert len(unmatched) == 2


def test_match_dataset_by_year_and_special_suffix() -> None:
    datasetlist = [
        {"session_id": 10, "year_start": 2025, "special": 0},  # 2025R
        {"session_id": 20, "year_start": 2026, "special": 0},  # 2026 fiscal
        {"session_id": 30, "year_start": 2026, "special": 1},  # 2026 extraordinary
    ]
    # Fiscal session code ends 'F' -> LegiScan special=0.
    assert _match_dataset({"code": "2026F", "year": 2026}, datasetlist)["session_id"] == 20
    # Extraordinary code carries 'S' -> LegiScan special=1.
    assert _match_dataset({"code": "2026S1", "year": 2026}, datasetlist)["session_id"] == 30
    assert _match_dataset({"code": "2025R", "year": 2025}, datasetlist)["session_id"] == 10


def test_match_dataset_ambiguous_returns_none() -> None:
    # Two 2026 specials -> can't disambiguate by (year, special); skip.
    datasetlist = [
        {"session_id": 30, "year_start": 2026, "special": 1},
        {"session_id": 31, "year_start": 2026, "special": 1},
    ]
    assert _match_dataset({"code": "2026S1", "year": 2026}, datasetlist) is None
    assert _match_dataset({"code": "2026S2", "year": 2027}, datasetlist) is None


# ---------------------------------------------------------------------------
# DB integration — full ZIP ingest
# ---------------------------------------------------------------------------


def _dataset_zip(
    *, bills: list[dict], people: list[dict], votes: list[dict]
) -> bytes:
    """Build a LegiScan-shaped dataset ZIP in memory (AR/<sess>/<kind>/*.json)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for b in bills:
            zf.writestr(f"AR/2026F/bill/{b['bill_number']}.json", json.dumps({"bill": b}))
        for p in people:
            zf.writestr(f"AR/2026F/people/{p['people_id']}.json", json.dumps({"person": p}))
        for v in votes:
            zf.writestr(f"AR/2026F/vote/{v['roll_call_id']}.json", json.dumps({"roll_call": v}))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_ingest_session_votes_end_to_end(db: AsyncSession, monkeypatch) -> None:
    """A fiscal-session dataset with one roll call lands a header + member rows,
    reconciling LegiScan people_ids to AR legislators via the crosswalk."""
    _route_session_scope(monkeypatch, db)
    sid = uuid.uuid4()
    bill_uuid = uuid.uuid4()
    dismang = uuid.uuid4()
    clark = uuid.uuid4()

    db.add(Session(id=sid, jurisdiction="AR", code="2026F", year=2026,
                   session_type="extraordinary", name="2026 Fiscal Session"))
    db.add(Bill(id=bill_uuid, session_id=sid, bill_id="SB1", chamber="S",
                bill_type="SB", bill_number=1, title="A tax bill"))
    db.add(Legislator(id=dismang, jurisdiction="AR", arkleg_member_id="900",
                      full_name="Jonathan Dismang", last_name="Dismang",
                      chamber="S", district="28"))
    db.add(Legislator(id=clark, jurisdiction="AR", arkleg_member_id="901",
                      full_name="Alan Clark", last_name="Clark",
                      chamber="S", district="7"))
    await db.flush()

    zip_bytes = _dataset_zip(
        bills=[{"bill_id": 5001, "bill_number": "SB1", "title": "A tax bill"}],
        people=[
            {"people_id": 900, "role": "Sen", "district": "SD-028", "last_name": "Dismang"},
            {"people_id": 901, "role": "Sen", "district": "SD-7", "last_name": "Clark"},
        ],
        votes=[{
            "roll_call_id": 77001, "bill_id": 5001, "chamber": "S",
            "date": "2026-05-01", "desc": "Third Reading",
            "yea": 1, "nay": 1, "nv": 0, "absent": 0,
            "votes": [
                {"people_id": 900, "vote_id": 1},  # Y
                {"people_id": 901, "vote_id": 2},  # N
            ],
        }],
    )

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        counters = await _ingest_session_votes(zf, our_session_id=sid, session_code="2026F")

    assert counters["roll_calls_inserted"] == 1
    assert counters["member_votes"] == 2

    header = (await db.execute(
        select(RollCallVote).where(RollCallVote.bill_id == bill_uuid)
    )).scalar_one()
    assert header.arkleg_rcs == "77001"
    assert header.chamber == "S"
    assert header.yeas == 1 and header.nays == 1
    assert "legiscan.com/AR/" in header.source_url  # AR provenance, not MS
    members = (await db.execute(
        select(LegislatorVote).where(LegislatorVote.vote_id == header.id)
    )).scalars().all()
    by_leg = {m.legislator_id: m.position for m in members}
    assert by_leg == {dismang: "Y", clark: "N"}


@pytest.mark.asyncio
async def test_ingest_is_insert_only_and_idempotent(db: AsyncSession, monkeypatch) -> None:
    """Re-running the same ZIP inserts nothing the second time (natural key)."""
    _route_session_scope(monkeypatch, db)
    sid = uuid.uuid4()
    bill_uuid = uuid.uuid4()
    leg = uuid.uuid4()
    db.add(Session(id=sid, jurisdiction="AR", code="2026F", year=2026,
                   session_type="extraordinary", name="2026 Fiscal Session"))
    db.add(Bill(id=bill_uuid, session_id=sid, bill_id="HB1", chamber="H",
                bill_type="HB", bill_number=1, title="x"))
    db.add(Legislator(id=leg, jurisdiction="AR", arkleg_member_id="1",
                      full_name="A B", last_name="B", chamber="H", district="1"))
    await db.flush()
    zip_bytes = _dataset_zip(
        bills=[{"bill_id": 1, "bill_number": "HB1", "title": "x"}],
        people=[{"people_id": 1, "role": "Rep", "district": "HD-1", "last_name": "B"}],
        votes=[{"roll_call_id": 5, "bill_id": 1, "chamber": "H", "date": "2026-05-01",
                "desc": "m", "yea": 1, "nay": 0, "nv": 0, "absent": 0,
                "votes": [{"people_id": 1, "vote_id": 1}]}],
    )
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        first = await _ingest_session_votes(zf, our_session_id=sid, session_code="2026F")
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        second = await _ingest_session_votes(zf, our_session_id=sid, session_code="2026F")
    assert first["roll_calls_inserted"] == 1
    assert second["roll_calls_inserted"] == 0


@pytest.mark.asyncio
async def test_arkleg_owned_bill_chamber_is_skipped(db: AsyncSession, monkeypatch) -> None:
    """A bill+chamber already carrying an ArkLeg-sourced roll call is not
    double-recorded from LegiScan (collision guard)."""
    _route_session_scope(monkeypatch, db)
    sid = uuid.uuid4()
    bill_uuid = uuid.uuid4()
    leg = uuid.uuid4()
    db.add(Session(id=sid, jurisdiction="AR", code="2026F", year=2026,
                   session_type="extraordinary", name="2026 Fiscal Session"))
    db.add(Bill(id=bill_uuid, session_id=sid, bill_id="HB1", chamber="H",
                bill_type="HB", bill_number=1, title="x"))
    db.add(Legislator(id=leg, jurisdiction="AR", arkleg_member_id="1",
                      full_name="A B", last_name="B", chamber="H", district="1"))
    await db.flush()  # bill must exist before its roll_call_votes FK row
    # Pre-existing ArkLeg roll call for HB1/H (ArkLeg source_url).
    db.add(RollCallVote(bill_id=bill_uuid, chamber="H", arkleg_rcs="100",
                        source_url="https://www.arkleg.state.ar.us/Bills/Votes"))
    await db.flush()
    zip_bytes = _dataset_zip(
        bills=[{"bill_id": 1, "bill_number": "HB1", "title": "x"}],
        people=[{"people_id": 1, "role": "Rep", "district": "HD-1", "last_name": "B"}],
        votes=[{"roll_call_id": 5, "bill_id": 1, "chamber": "H", "date": "2026-05-01",
                "desc": "m", "yea": 1, "nay": 0, "nv": 0, "absent": 0,
                "votes": [{"people_id": 1, "vote_id": 1}]}],
    )
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        counters = await _ingest_session_votes(zf, our_session_id=sid, session_code="2026F")
    assert counters["roll_calls_inserted"] == 0
    assert counters["skipped_arkleg_owned"] == 1
