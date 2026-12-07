"""Exercise ArkLeg's committee spellings across FTP, alias seeds and public reads."""

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from legtrack_platform.arkleg_committees import COMMITTEES, alias_key, committee_code
from legtrack_platform.models import (
    Committee,
    CommitteeAlias,
    CommitteeMember,
    Legislator,
    ScheduledMeeting,
    Session,
)
from legtrack_platform.scripts.seed_committee_aliases import SeedStats, seed_canonical
from legtrack_platform.workers.arkleg_ingester import (
    _committee_linker,
    _ingest_committees,
    _ingest_scheduled_meetings,
)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("Joint Budget - Personnel", "027"),
        ("jbc \u2013 special language", "028"),
        ("ALC - Occupational Licensing Review Subcommittee", "049"),
        ("Occupational Licensing", "049"),
        ("ALC-JBC PERSONNEL", None),
        ("ALC-JBC SPECIAL LANGUAGE", None),
        ("ALC-PERSONNEL", None),
        ("Occupational Licensing Task Force", None),
    ],
)
def test_scoped_names(name, code):
    assert committee_code(name) == code
    if code:
        assert alias_key(name) == COMMITTEES[code]


async def test_reingest_and_public_reads(db, endpoint_client):
    run = uuid4().hex[:8]
    session = Session(
        code=run, year=2095, start_date=date(2095, 1, 1), name="B02 test", session_type="regular"
    )
    member = Legislator(arkleg_member_id=run, full_name="B02 Member")
    db.add_all([session, member])
    await db.flush()
    # An earlier poll already stored one duplicate, with a real seat.
    legacy = Committee(
        session_id=session.id, name="Occupational Licensing", arkleg_committee_id="X49", chamber="J"
    )
    db.add(legacy)
    await db.flush()
    db.add(CommitteeMember(committee_id=legacy.id, legislator_id=member.id, role="chair"))
    await seed_canonical(db, SeedStats(), False, session_id=session.id)
    source = [
        "Joint Budget - Personnel|X27|H",
        "JBC-PERSONNEL|027|J",
        "Joint Budget - Special Language|X28|S",
        "JBC-SPECIAL LANGUAGE|028|J",
        "Occupational Licensing|X49|S",
        "ALC-OCCUPATIONAL LICENSING REVIEW SUBCOMMITTEE|049|J",
        "ALC-JBC PERSONNEL|013|J",
        "ALC-JBC SPECIAL LANGUAGE|019|J",
        "Judiciary - Senate|500|S",
    ]
    titles = {
        "X27": "JBC Personnel",
        "X28": "JBC Special Language",
        "X49": "Occupational Licensing",
        "500": "Judiciary - SENATE AND HOUSE",
        "ordinary": "Senate Judiciary",
    }
    meetings = "\n".join(
        f"{run}{key}|{'500' if key == 'ordinary' else key}|2095-02-15 12:00:00|151|1|{title}|||||"
        for key, title in titles.items()
    )
    first = None
    for iteration in range(2):
        await _ingest_committees(db, "\n".join(source), session.id)
        committees = (
            await db.scalars(select(Committee).where(Committee.session_id == session.id))
        ).all()
        by_code = {c.arkleg_committee_id: c for c in committees}
        assert set(by_code) == {"027", "028", "049", "013", "019", "500", "X49"}
        linker = await _committee_linker(db, session.id)
        await _ingest_scheduled_meetings(db, meetings, linker, {c.id: c.name for c in committees})
        stats = SeedStats()
        await seed_canonical(db, stats, False, session_id=session.id)
        observed = (
            await db.scalars(
                select(ScheduledMeeting).where(ScheduledMeeting.arkleg_meeting_id.startswith(run))
            )
        ).all()
        snapshot = {
            m.arkleg_meeting_id: (m.id, m.committee_id, m.arkleg_hearing_slug) for m in observed
        }
        assert len(snapshot) == len(titles)
        if iteration:
            assert stats.remapped == 0
            assert snapshot == first
        else:
            first = snapshot
        source.reverse()
    await _ingest_committees(db, "Joint Budget - Personnel|X27|H", session.id)
    partial_link = await _committee_linker(db, session.id)
    assert partial_link("X28", observed[0].meeting_date) == by_code["028"].id
    assert (
        await db.scalar(
            select(Committee.id).where(
                Committee.session_id == session.id, Committee.arkleg_committee_id == "X27"
            )
        )
        is None
    )
    assert snapshot[run + "X49"][1] == legacy.id
    assert snapshot[run + "X27"][1] == by_code["027"].id
    assert snapshot[run + "X28"][1] == by_code["028"].id
    raw_alias = await db.scalar(
        select(CommitteeAlias).where(
            CommitteeAlias.session_id == session.id,
            CommitteeAlias.normalized == "OCCUPATIONAL LICENSING",
        )
    )
    assert raw_alias.committee_id == by_code["049"].id
    db.add(CommitteeMember(committee_id=by_code["049"].id, legislator_id=member.id, role="member"))
    await db.commit()
    try:
        for key, code in (("X27", "027"), ("X28", "028"), ("X49", "049")):
            cid = str(by_code[code].id)
            alias = endpoint_client.get(
                "/api/committees/resolve-alias", params={"name": titles[key]}
            )
            assert alias.status_code == 200, alias.text
            assert alias.json()["committee_id"] == cid
            detail = endpoint_client.get(f"/api/hearings/{run}{key}").json()
            assert detail["committee"]["id"] == cid
        seats = endpoint_client.get(f"/api/legislators/{member.id}/committees").json()["committees"]
        assert [(c["committee_id"], c["role"]) for c in seats] == [
            (str(by_code["049"].id), "chair")
        ]
        roster = endpoint_client.get(f"/api/committees/{legacy.id}/members").json()
        assert roster["committee_id"] == str(by_code["049"].id)
        assert [(r["legislator_id"], r["role"]) for r in roster["members"]] == [
            (str(member.id), "chair")
        ]
        for chamber, keys in (("J", {"X27", "X28", "X49", "500"}), ("S", {"ordinary"})):
            listing = endpoint_client.get(
                "/api/hearings", params={"on_date": "2095-02-15", "chamber": chamber}
            )
            assert listing.status_code == 200, listing.text
            listed = listing.json()
            assert listed["total"] == len(keys)
            assert {h["arkleg_meeting_id"] for h in listed["hearings"]} == {run + k for k in keys}
            assert all(h["committee"]["chamber"] == chamber for h in listed["hearings"])
        assert endpoint_client.get(f"/api/hearings/{run}500").json()["committee"]["chamber"] == "J"
        assert by_code["500"].chamber == "S"
    finally:
        await db.execute(
            delete(ScheduledMeeting).where(ScheduledMeeting.arkleg_meeting_id.startswith(run))
        )
        await db.execute(delete(Session).where(Session.id == session.id))
        await db.execute(delete(Legislator).where(Legislator.id == member.id))
        await db.commit()
