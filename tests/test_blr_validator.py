"""BLR deterministic validation (BLR-01..09), per-action quarantine and moderation overlays."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest
from fastapi import HTTPException
from sqlalchemy import text

from legtrack_platform import admin_auth, auth
from legtrack_platform.api.anomalies import _explainer
from legtrack_platform.config import get_settings
from legtrack_platform.editorial_overlays import checked_payload, field_value
from legtrack_platform.workers import action_completeness as guard
from legtrack_platform.workers import arkleg_ingester as worker
from legtrack_platform.workers import arkleg_votes
from legtrack_platform.workers import blr_validator as blr
from legtrack_platform.workers.alert_events import emit_action_added_events
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

NOW = datetime(2025, 6, 1, tzinfo=UTC)
FIXTURE = Path(__file__).parent / "fixtures" / "vote_hb1156_rcs100_house_2025r.html"


def bill(measure="SB10", chamber="S", bill_type="B", introduced=date(2025, 1, 13), bid=None):
    return blr.BillInfo(bid or measure, measure, "2025R", chamber, bill_type, introduced)


def act(description, chamber, day, hour=12, minute=0, bill_id="SB10", rcs=None, code=None, aid=None):
    return {
        "id": aid or f"{bill_id}-{day}-{hour}-{minute}-{description[:12]}",
        "bill_id": bill_id,
        "action_date": datetime(2025, 1, day, hour, minute, tzinfo=UTC),
        "chamber": chamber,
        "action_code": code,
        "action_description": description,
        "sequence": 0,
        "arkleg_rcs": rcs,
    }


FILED = "Filed"
REFER_S = "Read first time, rules suspended, read second time, referred to JUDICIARY COMMITTEE - SENATE"
REFER_H = "Read the first time, rules suspended, read the second time and referred to the Committee on JUDICIARY"
DO_PASS_S = "Returned by the Committee, with the recommendation that it Do Pass"
PASS_S = "Read the third time and passed."
TO_HOUSE = "Ordered immediately transmitted to the House."
RECEIVED_H = "RECEIVED FROM THE SENATE"


def passed_senate(bill_id="SB10"):
    return [
        act(FILED, "S", 13, bill_id=bill_id),
        act(REFER_S, "S", 14, bill_id=bill_id),
        act(DO_PASS_S, "S", 15, bill_id=bill_id),
        act(PASS_S, "S", 16, bill_id=bill_id, rcs="10"),
        act(TO_HOUSE, "S", 16, 13, bill_id=bill_id),
    ]


def rules(findings):
    return sorted(f.rule for f in findings.values())


# ---------------------------------------------------------------------------
# Pure state machine
# ---------------------------------------------------------------------------


def enacted_history():
    return [
        *passed_senate(),
        act(RECEIVED_H, "H", 16, 14),
        act(REFER_H, "H", 16, 15),
        act("Returned by the Committee Do Pass", "H", 20),
        act("Read the third time and passed and ordered transmitted to the Senate.", "H", 21, rcs="20"),
        act("Returned to the Senate as passed.", "H", 21, 13),
        act("Returned from the House as passed.", "S", 21, 14),
        act("Reported correctly enrolled and ordered delivered to the Governor.", "S", 22),
        act("DELIVERED TO GOVERNOR.", "S", 22, 13),
        act("Notification that SB10 is now Act 12", "S", 25),
    ]


def test_clean_history_has_no_findings():
    replay = blr.replay_bill(bill(), enacted_history(), now=NOW)
    assert replay.findings == {}
    final = replay.states[-1][1]
    assert final.terminal_state == "enacted" and final.passed_house and final.passed_senate


def test_blr01_floor_vote_in_chamber_without_possession():
    rows = [*passed_senate(), act(RECEIVED_H, "H", 16, 14), act(PASS_S, "S", 17, rcs="11")]
    findings = blr.replay_bill(bill(), rows, now=NOW).findings
    assert rules(findings) == ["BLR-01"]
    finding = next(iter(findings.values()))
    assert finding.prior_state["location_chamber"] == "H"


def test_blr01_committee_action_in_wrong_chamber():
    rows = [act(FILED, "S", 13), act(REFER_H, "H", 14)]
    assert rules(blr.replay_bill(bill(), rows, now=NOW).findings) == ["BLR-01"]


def test_transfers_switch_possession_and_receipt_echo_does_not():
    # "Returned to the House as passed" posted on the Senate row right after
    # the House passed the bill is the receipt echo, not a new transfer.
    rows = [
        *passed_senate(),
        act(RECEIVED_H, "H", 16, 14),
        act(REFER_H, "H", 16, 15),
        act("Returned by the Committee Do Pass", "H", 18),
        act("Read the third time and passed and ordered transmitted to the Senate.", "H", 19),
        act("Returned to Senate as passed, as amended # 1", "H", 19, 13),
        act("Returned to the House as passed as amended # 1 .", "S", 19, 14),
        act("Re-referred to JUDICIARY COMMITTEE - SENATE", "S", 19, 15),
    ]
    findings = blr.replay_bill(bill(), rows, amendments={("H", "1")}, now=NOW).findings
    assert findings == {}


def test_blr02_floor_leap_from_committee_and_its_exemptions():
    leap = [act(FILED, "S", 13), act(REFER_S, "S", 14), act(PASS_S, "S", 15)]
    assert rules(blr.replay_bill(bill(), leap, now=NOW).findings) == ["BLR-02"]
    for release in (DO_PASS_S, "Rules suspended.", "Withdrawn from Committee and placed on calendar."):
        ok = [act(FILED, "S", 13), act(REFER_S, "S", 14), act(release, "S", 14, 15), act(PASS_S, "S", 15)]
        assert blr.replay_bill(bill(), ok, now=NOW).findings == {}, release


def test_blr03_vote_math():
    rows = [act(FILED, "S", 13), act(DO_PASS_S, "S", 14), act(PASS_S, "S", 15, rcs="7")]
    over = blr.replay_bill(bill(), rows, votes={("S", "7"): blr.Vote(30, 6, 0, 0, 0)}, now=NOW)
    assert [f.detail for f in over.findings.values()] == ["roll call totals 36, above the 35-member Senate"]
    short = blr.replay_bill(bill(), rows, votes={("S", "7"): blr.Vote(17, 10)}, now=NOW)
    assert rules(short.findings) == ["BLR-03"]
    assert blr.replay_bill(bill(), rows, votes={("S", "7"): blr.Vote(18, 10)}, now=NOW).findings == {}
    failed = [act(FILED, "H", 13), act("Read the third time and failed.", "H", 15, rcs="9")]
    house = bill("HB10", "H")
    assert rules(blr.replay_bill(house, failed, votes={("H", "9"): blr.Vote(75, 20)}, now=NOW).findings) == [
        "BLR-03"
    ]
    assert blr.replay_bill(house, failed, votes={("H", "9"): blr.Vote(74, 20)}, now=NOW).findings == {}


def test_blr03_vote_page_header_cross_check():
    parsed = arkleg_votes.parse_vote_html(FIXTURE.read_text(encoding="utf-8", errors="replace"))
    assert parsed.bill_id == "HB1156" and parsed.chamber == "House"
    assert arkleg_votes.vote_page_mismatch(parsed, bill_id="HB1156", chamber="H") is None
    assert "differs" in arkleg_votes.vote_page_mismatch(parsed, bill_id="HB1165", chamber="H")
    assert "differs" in arkleg_votes.vote_page_mismatch(parsed, bill_id="HB1156", chamber="S")
    parsed.yeas = 101
    assert "exceeds" in arkleg_votes.vote_page_mismatch(parsed, bill_id="HB1156", chamber="H")


def test_blr04_terminal_resurrection_and_allowed_followups():
    late = [*enacted_history(), act("Returned by the Committee Do Pass", "H", 27)]
    assert rules(blr.replay_bill(bill(), late, now=NOW).findings) == ["BLR-04"]
    withdrawn = [act(FILED, "H", 13), act("WITHDRAWN BY AUTHOR", "H", 14)]
    follow = [*withdrawn, act("Recommended for study in the Interim by the Committee on JUDICIARY", "H", 15)]
    assert blr.replay_bill(bill("HB10", "H"), follow, now=NOW).findings == {}
    failed = [
        act(FILED, "S", 13), act(DO_PASS_S, "S", 14),
        act("Died on the Senate Calendar Having Failed to Pass", "S", 15),
        act("Motion to Expunge the Vote by which SB10 failed to pass. Motion carried.", "S", 16),
        act(PASS_S, "S", 17),
    ]
    assert blr.replay_bill(bill(), failed, now=NOW).findings == {}


def test_blr05_enactment_needs_both_chambers_except_simple_resolutions():
    rows = [*passed_senate(), act("DELIVERED TO GOVERNOR.", "S", 18)]
    findings = blr.replay_bill(bill(), rows, now=NOW).findings
    assert rules(findings) == ["BLR-05"]
    assert "House" in next(iter(findings.values())).detail
    resolution = [act(FILED, "H", 13), act("READ AND ADOPTED.", "H", 14)]
    assert blr.replay_bill(bill("HR1001", "H", "R"), resolution, now=NOW).findings == {}


def test_blr06_phantom_amendment_reference():
    rows = [act(FILED, "S", 13), act("Amendment No. 2 read and adopted and the bill ordered engrossed.", "S", 14)]
    assert rules(blr.replay_bill(bill(), rows, amendments={("S", "1")}, now=NOW).findings) == ["BLR-06"]
    assert blr.replay_bill(bill(), rows, amendments={("S", "2")}, now=NOW).findings == {}
    # "as amended # 1" in a return message may name either chamber's amendment.
    loose = [act(FILED, "S", 13), act("Returned from the House as passed as amended # 1 .", "S", 14)]
    assert blr.replay_bill(bill(), loose, amendments={("H", "1")}, now=NOW).findings == {}


def test_blr07_temporal_sanity():
    early = [act(FILED, "S", 10)]
    assert rules(blr.replay_bill(bill(introduced=date(2025, 1, 13)), early, now=NOW).findings) == ["BLR-07"]
    edge = [act(FILED, "S", 12, 20)]  # one local day early is tolerated
    assert blr.replay_bill(bill(introduced=date(2025, 1, 13)), edge, now=NOW).findings == {}
    future = [act(FILED, "S", 20)]
    assert rules(blr.replay_bill(bill(), future, now=datetime(2025, 1, 18, tzinfo=UTC)).findings) == ["BLR-07"]


def test_candidate_bills_suggest_the_bill_the_clerk_meant():
    sb10, sb100, sb11 = bill("SB10", bid="b10"), bill("SB100", bid="b100"), bill("SB11", bid="b11")
    actions = [
        *[dict(r, bill_id="b10") for r in passed_senate("SB10")[:2]],
        *[dict(r, bill_id="b100", id=r["id"] + "x") for r in passed_senate("SB100")[:3]],
        *[dict(r, bill_id="b11", id=r["id"] + "y") for r in passed_senate("SB11")[:2]],
        act(PASS_S, "S", 17, bill_id="b10", aid="suspect", code="V1"),
    ]
    findings = blr.validate({"b10": sb10, "b100": sb100, "b11": sb11}, actions, now=NOW)
    assert list(findings) == ["suspect"]
    assert findings["suspect"].rule == "BLR-02"
    assert findings["suspect"].candidate_bills == ["SB100"]
    assert blr.similar_measures("SB10", ["SB100", "SB1", "SB11", "SB210", "SB321", "HB10", "SB10"]) == [
        "SB1", "SB11", "SB100", "SB210",
    ]


def test_approved_and_suppressed_rows():
    rows = [act(FILED, "S", 13), act(REFER_S, "S", 14), act(PASS_S, "S", 15, aid="leap")]
    assert blr.replay_bill(bill(), rows, now=NOW, approved=frozenset({"leap"})).findings == {}
    replay = blr.replay_bill(bill(), rows, now=NOW, suppressed=frozenset({"leap"}))
    assert replay.findings == {} and not replay.states[-1][1].passed_senate


def test_suspect_rows_do_not_advance_state():
    rows = [act(FILED, "S", 13), act(REFER_S, "S", 14), act(PASS_S, "S", 15), act(TO_HOUSE, "S", 15, 13)]
    replay = blr.replay_bill(bill(), rows, now=NOW)
    assert rules(replay.findings) == ["BLR-02"]
    assert not replay.states[-1][1].passed_senate


def test_blr08_metadata_mutation_guard_rules():
    prior = {"title": "AN ACT TO AMEND THE LAW CONCERNING SCHOOL BUSES AND STUDENT SAFETY", "subtitle": "x" * 40,
             "chamber": "S", "bill_type": "B"}
    assert blr.metadata_mutation(prior, {**prior, "title": ""}, amended=False) == ["title"]
    assert blr.metadata_mutation(prior, {**prior, "title": "AN ACT"}, amended=False) == ["title"]
    assert blr.metadata_mutation(prior, {**prior, "title": "AN ACT"}, amended=True) == []
    assert blr.metadata_mutation(prior, {**prior, "chamber": "H", "bill_type": "R"}, amended=True) == [
        "chamber", "bill_type",
    ]
    assert blr.metadata_mutation(prior, dict(prior), amended=False) == []


def test_blr09_classifies_truncation_versus_targeted_correction():
    def rows(n, bills=1):
        return [{"id": f"r{i}", "bill_id": f"b{i % bills}"} for i in range(n)]
    assert guard.classify_disappearance([], 1000, set()) == "none"
    assert guard.classify_disappearance(rows(1), 1000, set()) == "targeted"
    assert guard.classify_disappearance(rows(5, 3), 1000, set()) == "targeted"
    assert guard.classify_disappearance(rows(5, 4), 1000, set()) == "hold"
    assert guard.classify_disappearance(rows(6), 1000, set()) == "hold"
    assert guard.classify_disappearance(rows(26), 100000, set()) == "mass"
    assert guard.classify_disappearance(rows(3), 100, set()) == "mass"  # above 2%
    quarantined = {f"r{i}" for i in range(12)}
    assert guard.classify_disappearance(rows(12, 12), 10000, quarantined) == "targeted"
    assert guard.classify_disappearance(rows(30, 30), 10000, {f"r{i}" for i in range(30)}) == "mass"


def test_moderation_overlay_payloads():
    assert checked_payload("bill_action", "suppress_action", {}) == {}
    assert checked_payload("bill_action", "approve_quarantined", {"reason": " ok "}) == {"reason": "ok"}
    assert checked_payload("bill", "hide_bill", {"reason": "Test bill"}) == {"reason": "Test bill"}
    assert field_value("hide_bill", {"reason": "Test bill"}) == ("hide_bill", "Test bill")
    for target, kind, payload in [
        ("bill", "suppress_action", {}),
        ("bill_action", "hide_bill", {}),
        ("bill_action", "editorial_note", {"note": "x"}),
        ("bill", "hide_bill", {"reason": ""}),
        ("bill", "hide_bill", {"extra": 1}),
    ]:
        with pytest.raises(HTTPException):
            checked_payload(target, kind, payload)


# ---------------------------------------------------------------------------
# Database: ingest, quarantine, alerts, BLR-09 reconciliation
# ---------------------------------------------------------------------------


def line(description, stamp, measure, code, chamber="S", rcs="", action_code="Z1"):
    return f"1|S|SB|1|{action_code}|{stamp}|{description}|{chamber}|{rcs}|{measure}|{code}"


@pytest.fixture
async def seeded(db, monkeypatch, test_user):
    async def no_storage(*args, **kwargs):
        return None

    monkeypatch.setattr(guard.storage, "put_bytes", no_storage)
    run = uuid4().hex[:8]
    code = f"T{run}"
    sid = (await db.execute(text(
        "INSERT INTO sessions (id, code, year, session_type, name) VALUES (gen_random_uuid(), :c, 2025, 'regular', 'BLR')"
        " RETURNING id"), {"c": code})).scalar_one()
    index = {"_session_codes": {code: sid}}
    for measure, number in (("SB10", 10), ("SB100", 100)):
        bid = (await db.execute(text(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, introduced_date)"
            " VALUES (gen_random_uuid(), :s, :m, 'S', 'B', :n, 'AN ACT CONCERNING SYNTHETIC TESTING', '2025-01-13')"
            " RETURNING id"), {"s": sid, "m": measure, "n": number})).scalar_one()
        index[(sid, measure)] = bid
    await db.execute(text("INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES (:u, :b, 'monitor')"),
                     {"u": test_user.id, "b": index[(sid, "SB10")]})
    yield db, index, sid, code
    await db.rollback()


def base_feed(code):
    # Enough history that one corrected row is under 2% of the session (BLR-09).
    return [
        line(FILED, "2025-01-13 10:00:00", "SB10", code),
        line(REFER_S, "2025-01-14 10:00:00", "SB10", code, action_code="C2"),
        line(FILED, "2025-01-13 10:00:00", "SB100", code),
        line(REFER_S, "2025-01-14 10:00:00", "SB100", code, action_code="C2"),
        line(DO_PASS_S, "2025-01-15 10:00:00", "SB100", code, action_code="C6"),
        *[line(f"Synthetic procedural note {i}", f"2025-01-14 11:{i:02d}:00", "SB100", code) for i in range(55)],
    ]


async def statuses(db, bid):
    return (await db.execute(text(
        "SELECT action_description, validation_status FROM bill_actions WHERE bill_id=:b ORDER BY action_date"
    ), {"b": bid})).all()


async def ledger(db, bid):
    return (await db.execute(text(
        "SELECT rule, status, candidate_bills, anomaly_id, resolution FROM bill_action_quarantine WHERE bill_id=:b"
        " ORDER BY first_seen_at"), {"b": bid})).mappings().all()


@pytest.mark.parametrize("live", [False, True])
async def test_quarantine_shadow_and_live_then_auto_reconcile(seeded, monkeypatch, live):
    db, index, sid, code = seeded
    monkeypatch.setattr(get_settings(), "blr_quarantine_enabled", live)
    sb10, sb100 = index[(sid, "SB10")], index[(sid, "SB100")]
    feed = base_feed(code)
    await worker._ingest_bill_actions(db, "\n".join(feed), index)
    assert {s for _, s in await statuses(db, sb10)} == {"clean"}
    # The clerk keys SB100's third reading onto SB10, still in committee.
    typo = line(PASS_S, "2025-01-16 10:00:00", "SB10", code, rcs="55", action_code="V1")
    await worker._ingest_bill_actions(db, "\n".join([*feed, typo]), index)
    expected = "quarantined" if live else "clean"
    assert (await statuses(db, sb10))[-1] == (PASS_S, expected)
    entry = (await ledger(db, sb10))[0]
    assert entry["rule"] == "BLR-02" and entry["status"] == ("quarantined" if live else "flagged")
    assert entry["candidate_bills"] == ["SB100"]
    anomaly = (await db.execute(text("SELECT rule, payload FROM anomalies WHERE id=:i"),
                                {"i": entry["anomaly_id"]})).one()
    assert anomaly.rule == blr.ANOMALY_RULE
    assert anomaly.payload["blr_rule"] == "BLR-02"
    assert anomaly.payload["mode"] == ("live" if live else "shadow")
    assert anomaly.payload["prior_state"]["in_committee"] is True
    assert anomaly.payload["suspect_row"]["action_description"] == PASS_S
    assert anomaly.payload["bill_id"] == "SB10" and anomaly.payload["bill_uuid"] == str(sb10)
    assert "third reading" in _explainer(blr.ANOMALY_RULE, anomaly.payload)
    status = (await db.execute(text("SELECT status FROM bills WHERE id=:b"), {"b": sb10})).scalar_one()
    assert status == (REFER_S if live else PASS_S)
    await emit_action_added_events(db)
    emitted = set((await db.execute(text(
        "SELECT payload->>'action_description' FROM alert_events WHERE bill_id=:b AND event_type='action_added'"
    ), {"b": sb10})).scalars().all())
    assert (PASS_S in emitted) is (not live)
    # A repeat poll keeps one open ledger row.
    await worker._ingest_bill_actions(db, "\n".join([*feed, typo]), index)
    assert len(await ledger(db, sb10)) == 1
    # BLR fixes the typo: the row moves to SB100. One missing row on one bill
    # is a targeted correction (BLR-09), not a destructive snapshot.
    fixed = line(PASS_S, "2025-01-16 10:00:00", "SB100", code, rcs="55", action_code="V1")
    await worker._ingest_bill_actions(db, "\n".join([*feed, fixed]), index)
    assert PASS_S not in [d for d, _ in await statuses(db, sb10)]
    assert (await statuses(db, sb100))[-1] == (PASS_S, "clean")
    closed = (await ledger(db, sb10))[0]
    assert closed["status"] == "reconciled"
    correction = (await db.execute(text(
        "SELECT payload FROM anomalies WHERE rule=:r AND payload->'missing_bill_ids' ? :b"
    ), {"r": guard.CORRECTION_RULE, "b": str(sb10)})).scalar_one()
    assert correction["missing_count"] == 1 and correction["added_count"] == 1
    assert (await db.execute(text("SELECT count(*) FROM anomalies WHERE rule=:r AND payload->'session_ids' ? :s"),
                             {"r": guard.REJECTION_RULE, "s": str(sid)})).scalar_one() == 0


async def test_blr06_grace_window_then_quarantine(seeded, monkeypatch):
    db, index, sid, code = seeded
    monkeypatch.setattr(get_settings(), "blr_quarantine_enabled", True)
    sb100 = index[(sid, "SB100")]
    feed = [*base_feed(code), line("Amendment No. 1 read and adopted and the bill ordered engrossed.",
                                   "2025-01-16 09:00:00", "SB100", code, action_code="A2")]
    await worker._ingest_bill_actions(db, "\n".join(feed), index)
    assert (await statuses(db, sb100))[-1][1] == "clean"
    assert [(e["rule"], e["status"], e["anomaly_id"]) for e in await ledger(db, sb100)] == [("BLR-06", "grace", None)]
    await worker._ingest_bill_actions(db, "\n".join(feed), index)
    assert (await statuses(db, sb100))[-1][1] == "quarantined"
    entry = (await ledger(db, sb100))[0]
    assert entry["status"] == "quarantined" and entry["anomaly_id"] is not None
    # The amendments file catches up: the row clears on the next poll.
    await db.execute(text("INSERT INTO amendments (id, bill_id, amendment_number, chamber, status)"
                          " VALUES (gen_random_uuid(), :b, '1', 'S', 'adopted')"), {"b": sb100})
    await worker._ingest_bill_actions(db, "\n".join(feed), index)
    assert (await statuses(db, sb100))[-1][1] == "clean"
    assert (await ledger(db, sb100))[0]["status"] == "cleared"


async def test_mass_truncation_is_still_held(seeded):
    db, index, sid, code = seeded
    feed = base_feed(code) + [
        line(f"Synthetic floor note {i}", f"2025-01-16 10:{i:02d}:00", "SB100", code) for i in range(30)
    ]
    await worker._ingest_bill_actions(db, "\n".join(feed), index)
    before = (await db.execute(text("SELECT count(*) FROM bill_actions WHERE bill_id=:b"),
                               {"b": index[(sid, "SB100")]})).scalar_one()
    await worker._ingest_bill_actions(db, "\n".join(feed[:-30] + feed[-1:]), index)
    after = (await db.execute(text("SELECT count(*) FROM bill_actions WHERE bill_id=:b"),
                              {"b": index[(sid, "SB100")]})).scalar_one()
    assert before == after == 88
    held = (await db.execute(text("SELECT payload FROM anomalies WHERE rule=:r AND payload->'session_ids' ? :s"),
                             {"r": guard.REJECTION_RULE, "s": str(sid)})).scalar_one()
    assert held["missing_count"] == 29 and held["blr09_verdict"] == "mass"


async def test_blr08_ingest_keeps_prior_title(seeded):
    db, index, sid, code = seeded
    fields = ["S", "B", "10", "", "", "", "", "", "", "", "SYN10", "", "", "01/13/2025", "", "", "SB10", code]
    await worker._ingest_bills(db, "|".join(fields))
    row = (await db.execute(text("SELECT title, chamber FROM bills WHERE id=:b"),
                            {"b": index[(sid, "SB10")]})).one()
    assert row.title == "AN ACT CONCERNING SYNTHETIC TESTING" and row.chamber == "S"
    kept = (await db.execute(text(
        "SELECT payload FROM anomalies WHERE rule=:r AND payload->>'bill_uuid' = :b"
    ), {"r": blr.METADATA_RULE, "b": str(index[(sid, "SB10")])})).scalar_one()
    assert kept["bill_id"] == "SB10"
    assert kept["kept_fields"] == ["title"]


# ---------------------------------------------------------------------------
# Moderation overlays through the API
# ---------------------------------------------------------------------------

API = "/admin/editorial-overlays"


@pytest.fixture
async def published(test_user):
    conn = await asyncpg.connect(TEST_DB_DSN)
    run = uuid4().hex[:8]
    sid, bid = uuid4(), uuid4()
    actions = [uuid4() for _ in range(3)]
    await conn.execute("INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,2027,'regular','BLR')",
                       sid, f"T{run}")
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status)"
        " VALUES ($1,$2,$3,'S','B',1,'TEST BILL FOR ENGROSSING','Filed')", bid, sid, f"SB{run[:4]}")
    for i, (aid, description, status) in enumerate(zip(actions, [FILED, REFER_S, PASS_S],
                                                       ["clean", "clean", "quarantined"], strict=True)):
        await conn.execute(
            "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_description, sequence, validation_status)"
            " VALUES ($1,$2,$3,'S',$4,0,$5)", aid, bid, datetime(2026, 11, 16 + i, tzinfo=UTC), description, status)
    await conn.execute(
        "INSERT INTO bill_action_quarantine (action_id, bill_id, rule, status, suspect_row)"
        " VALUES ($1,$2,'BLR-02','quarantined','{}'::jsonb)", actions[2], bid)
    await conn.execute("INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1,$2,'monitor')", test_user.id, bid)
    try:
        yield conn, sid, bid, actions, f"SB{run[:4]}", f"T{run}"
    finally:
        await conn.execute("DELETE FROM sessions WHERE id=$1", sid)
        await conn.close()


@pytest.fixture
def admin_token(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "admin_api_tokens_json", '{"blr-token":"desk@example.test"}')
    monkeypatch.setattr(settings, "admin_emails_csv", "desk@example.test")
    return {"X-Admin-Token": "blr-token"}


def overlay(client, headers, kind, target_type, target_id, payload=None):
    return client.post(API, headers=headers, json={
        "jurisdiction": "AR", "target_type": target_type, "target_id": str(target_id),
        "overlay_kind": kind, "payload": payload or {},
    })


async def test_approve_and_suppress_take_effect_immediately(endpoint_client, published, admin_token):
    conn, _, bid, actions, _, _ = published
    approved = overlay(endpoint_client, admin_token, "approve_quarantined", "bill_action", actions[2],
                       {"reason": "Verified against the House journal"})
    assert approved.status_code == 200, approved.text
    assert await conn.fetchval("SELECT validation_status FROM bill_actions WHERE id=$1", actions[2]) == "approved"
    assert await conn.fetchval("SELECT status FROM bill_action_quarantine WHERE action_id=$1", actions[2]) == "approved"
    assert await conn.fetchval("SELECT status FROM bills WHERE id=$1", bid) == PASS_S
    timeline = endpoint_client.get(f"/api/bills/{bid}").json()["actions"]
    assert PASS_S in [a["action_description"] for a in timeline]

    suppressed = overlay(endpoint_client, admin_token, "suppress_action", "bill_action", actions[1])
    assert suppressed.status_code == 200, suppressed.text
    assert await conn.fetchval("SELECT validation_status FROM bill_actions WHERE id=$1", actions[1]) == "suppressed"
    timeline = endpoint_client.get(f"/api/bills/{bid}").json()["actions"]
    assert REFER_S not in [a["action_description"] for a in timeline]
    # Undo the suppression: the row is clean again and the overlay history stays.
    revoked = endpoint_client.delete(f"{API}/{suppressed.json()['id']}", headers=admin_token)
    assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"
    assert await conn.fetchval("SELECT validation_status FROM bill_actions WHERE id=$1", actions[1]) == "clean"


async def test_quarantined_row_is_hidden_from_timeline(endpoint_client, published):
    _, _, bid, _, _, _ = published
    timeline = endpoint_client.get(f"/api/bills/{bid}").json()["actions"]
    assert [a["action_description"] for a in timeline] == [FILED, REFER_S]


async def test_hide_bill_removes_listing_search_detail_and_alerts(endpoint_client, published, admin_token):
    conn, _, bid, _, measure, code = published
    listed = endpoint_client.get("/api/bills", params={"session_code": code, "jurisdiction": "ALL"}).json()
    assert listed["total"] == 1
    hidden = overlay(endpoint_client, admin_token, "hide_bill", "bill", bid, {"reason": "Clerk test bill"})
    assert hidden.status_code == 200, hidden.text
    listed = endpoint_client.get("/api/bills", params={"session_code": code, "jurisdiction": "ALL"}).json()
    assert listed["total"] == 0 and listed["bills"] == []
    assert endpoint_client.get(f"/api/bills/{bid}").status_code == 404
    assert endpoint_client.get(f"/api/bills/{measure}", params={"session_code": code}).status_code == 404
    assert await conn.fetchval("SELECT count(*) FROM bill_watchers WHERE bill_id=$1", bid) == 0
    # The bill and its history stay in the database for audit.
    assert await conn.fetchval("SELECT count(*) FROM bill_actions WHERE bill_id=$1", bid) == 3
    assert await conn.fetchval(
        "SELECT count(*) FROM editorial_overlay_audit WHERE overlay_id=$1", UUID(hidden.json()["id"])
    ) == 1
    endpoint_client.delete(f"{API}/{hidden.json()['id']}", headers=admin_token)
    assert endpoint_client.get(f"/api/bills/{bid}").status_code == 200
    assert await conn.fetchval("SELECT count(*) FROM bill_watchers WHERE bill_id=$1", bid) == 1


async def test_moderation_requires_platform_admin(endpoint_client, published, monkeypatch, test_user):
    _, _, bid, actions, _, _ = published
    settings = get_settings()
    monkeypatch.setattr(settings, "editorial_operator_states", {"org_blr": "AR"})
    monkeypatch.setattr(auth, "verify_claims", lambda token: {
        "sub": test_user.clerk_user_id, "o": {"id": "org_blr", "rol": "operator_admin", "slg": "Desk"},
    })

    async def not_admin(_):
        return "member@example.test"

    monkeypatch.setattr(admin_auth, "_resolve_email", not_admin)
    headers = {"Authorization": "Bearer desk"}
    assert overlay(endpoint_client, headers, "hide_bill", "bill", bid).status_code == 403
    assert overlay(endpoint_client, headers, "suppress_action", "bill_action", actions[0]).status_code == 403
    # The same desk still writes its own presentation overlays.
    note = overlay(endpoint_client, headers, "editorial_note", "bill", bid, {"note": "Desk note"})
    assert note.status_code == 200, note.text


# ---------------------------------------------------------------------------
# Migration round trip
# ---------------------------------------------------------------------------


async def test_migration_round_trip():
    name = "blr_migration_" + uuid4().hex
    admin = await asyncpg.connect(TEST_DB_DSN)
    await admin.execute(f"CREATE DATABASE {name}")
    try:
        url = TEST_DB_URL.rsplit("/", 1)[0] + "/" + name
        conn = await asyncpg.connect(TEST_DB_DSN.rsplit("/", 1)[0] + "/" + name)
        try:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            for direction, rev, exists in [
                ("upgrade", "20261208_blr_action_quarantine", True),
                ("downgrade", "20261207_report_snap_org_shares", False),
                ("upgrade", "20261208_blr_action_quarantine", True),
            ]:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "alembic", direction, rev,
                    env={**os.environ, "DATABASE_URL": url}, stderr=asyncio.subprocess.PIPE,
                )
                _, error = await proc.communicate()
                assert proc.returncode == 0, error.decode()
                assert await conn.fetchval(
                    "SELECT to_regclass('bill_action_quarantine') IS NOT NULL") == exists
                assert await conn.fetchval(
                    "SELECT count(*) FROM information_schema.columns WHERE table_name='bill_actions'"
                    " AND column_name='validation_status'") == int(exists)
                assert await conn.fetchval("SELECT to_regclass('bill_watchers') IS NOT NULL")
        finally:
            await conn.close()
    finally:
        await admin.execute(f"DROP DATABASE {name}")
        await admin.close()


def test_backtest_report_shape():
    bills = {"b": bill("SB10", bid="b")}
    rows = [dict(r, bill_id="b") for r in [act(FILED, "S", 13), act(REFER_S, "S", 14), act(PASS_S, "S", 15)]]
    findings = blr.validate(bills, rows, now=NOW)
    report = blr.report(bills, rows, findings)
    assert report["actions"] == 3 and report["flagged"] == 1
    assert report["by_rule"] == {"BLR-02": 1}
    assert json.dumps(report, default=str)
    assert report["by_session"]["2025R"] == {"actions": 3, "flagged": 1}
    assert report["examples"]["BLR-02"][0]["detail"].startswith("third reading")
