"""Arkansas registry imports, bill-specific witness evidence, and the public F-138 contract."""

import csv
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform import stakeholders
from legtrack_platform.citation_index import refresh_citations
from legtrack_platform.db import get_session
from legtrack_platform.main import app
from legtrack_platform.models import (
    Bill,
    BillVersion,
    BillVersionText,
    Committee,
    CommitteeAgenda,
    ScheduledMeeting,
    Session,
    StakeholderRegistration,
)
from legtrack_platform.stakeholder_import import import_registrations

from .conftest import TEST_DB_URL


@pytest.mark.parametrize("suffix", ["csv", "json"])
async def test_cli_upserts_client_rows(db, tmp_path, suffix):
    path = tmp_path / f"register.{suffix}"
    key = uuid4().hex
    rows = [
        {
            "Filing Entity ID": key,
            "Lobbyist": "Test Registrant",
            "Principal Name": client,
            "Subjects": "commerce;Alcohol, Tobacco & Gaming",
            "Code Chapters": "Title 26;26-51-201",
            "Lobbying Year": 2026,
        }
        for client in ("Test Council", "Test Company, Inc.", "Test Council")
    ]

    def run():
        if suffix == "json":
            path.write_text(json.dumps({"data": {"items": rows}}))
        else:
            with path.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=rows[0])
                writer.writeheader()
                writer.writerows(rows)
        result = subprocess.run(
            [sys.executable, "-m", "legtrack_platform.stakeholder_import", str(path)],
            env={**os.environ, "DATABASE_URL": TEST_DB_URL},
            text=True,
            capture_output=True,
            check=True,
        )
        assert result.stdout.strip() == "Imported 1 registrations."

    async def stored():
        return (
            await db.scalars(
                select(StakeholderRegistration)
                .where(StakeholderRegistration.source_key == key)
                .execution_options(populate_existing=True)
            )
        ).one()

    try:
        run()
        first = await stored()
        assert first.clients == ["Test Company, Inc.", "Test Council"]
        assert first.subjects == ["Alcohol, Tobacco & Gaming", "Business & Commerce"]
        assert first.code_chapters == ["26", "26-51"]
        original_id, original_created, original_updated = (
            first.id,
            first.created_at,
            first.updated_at,
        )
        run()
        assert (await stored()).updated_at == original_updated
        rows.pop(1)
        for row in rows:
            row["Lobbying Year"] = 2027
        run()
        updated = await stored()
        assert (updated.id, updated.created_at) == (original_id, original_created)
        assert updated.updated_at > original_updated
        assert (updated.clients, updated.registration_year) == (["Test Council"], 2027)
    finally:
        await db.execute(
            delete(StakeholderRegistration).where(StakeholderRegistration.source_key == key)
        )
        await db.commit()


async def test_bad_file_is_atomic_and_fallback_keys_are_normalized(db, tmp_path):
    path = tmp_path / "registry.json"
    row = {"kind": "association", "name": " Test   Council ", "code_chapters": ["19-11"]}
    path.write_text(json.dumps([row, {**row, "code_chapters": ["26bogus"]}]))
    with pytest.raises(ValueError, match="Registration 2"):
        await import_registrations(db, path)
    query = select(StakeholderRegistration).where(
        StakeholderRegistration.source_key == "association:test council"
    )
    assert await db.scalar(query) is None
    path.write_text(
        json.dumps(
            [
                row,
                {**row, "name": "TEST COUNCIL"},
                {"clientName": "Test Employer", "guid": "test-client-id", "lobbyingYear": 2026},
            ]
        )
    )
    assert await import_registrations(db, path) == 2
    assert (await db.scalars(query)).one().name == "Test Council"
    principal = (
        await db.scalars(
            select(StakeholderRegistration).where(
                StakeholderRegistration.source_key == "test-client-id"
            )
        )
    ).one()
    assert (principal.kind, principal.name, principal.clients) == ("principal", "Test Employer", [])


@pytest.fixture
async def api(db):
    async def session():
        yield db

    app.dependency_overrides[get_session] = session
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_session)


async def seed_bill(db, jurisdiction="AR"):
    session = Session(
        code=uuid4().hex[:8],
        jurisdiction=jurisdiction,
        year=2025,
        name="Test session",
        session_type="regular",
    )
    bill = Bill(
        bill_id="HB9001",
        session=session,
        bill_number=9001,
        bill_type="B",
        chamber="H",
        title="A test bill",
        subjects=["taxation"],
    )
    version = BillVersion(bill=bill, version_label="Filed")
    db.add(version)
    await db.flush()
    db.add(BillVersionText(bill_version_id=version.id, text_content="See § 26-51-201."))
    await db.flush()
    await refresh_citations(db, [version.id])
    await db.flush()
    return bill, version


def item(name, kind, via, **fields):
    return {
        "name": name,
        "kind": kind,
        "matched_via": via,
        "citation": None,
        "subject": None,
        "committee": None,
        "clients": None,
        **fields,
    }


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {
            "Authorization": "Bearer personal-test-token",
            "X-SG-User": "user_lobbyist",
            "X-SG-Org": "-",
        },
        {
            "Authorization": "Bearer org-test-token",
            "X-SG-User": "user_staff",
            "X-SG-Org": "org_test_association",
        },
    ],
    ids=["public", "personal", "organization"],
)
async def test_bill_and_draft_contract_all_seats(db, api, headers):
    bill, version = await seed_bill(db)
    path = f"/api/bills/{bill.id}"
    assert (await api.get(path, headers=headers)).json()["impacted_stakeholders"] == []
    for key, name, kind, chapters, labels in [
        ("1", "Chapter Match", "lobbyist", ["26-51"], ["Taxation & Revenue"]),
        ("2", "A Title Match", "agency", ["26"], []),
        ("3", "Subject Match", "university", [], ["Taxation & Revenue"]),
        ("4", "Wrong Title", "association", ["2"], []),
        ("5", "Wrong Chapter", "association", ["26-5", "26-510"], []),
        ("6", " chapter   MATCH ", "lobbyist", ["26"], []),
        ("7", "Chapter Match", "principal", ["26-51"], []),
    ]:
        db.add(
            StakeholderRegistration(
                source_key=key,
                name=name,
                kind=kind,
                code_chapters=chapters,
                clients=["Test Client"] if key == "1" else [],
                subjects=labels,
            )
        )
    await db.flush()
    expected = [
        item("Chapter Match", "lobbyist", "code", citation="§ 26-51-201", clients=["Test Client"]),
        item("Chapter Match", "principal", "code", citation="§ 26-51-201", clients=[]),
        item("A Title Match", "agency", "code", citation="§ 26-51-201", clients=[]),
        item("Subject Match", "university", "subject", subject="Taxation & Revenue", clients=[]),
    ]
    detail = (await api.get(path, headers=headers)).json()
    assert detail["impacted_stakeholders"] == expected
    assert (await api.get(path + "/stakeholders?limit=2", headers=headers)).json() == {
        "bill_id": str(bill.id),
        "impacted_stakeholders": expected[:2],
    }
    match = "/api/stakeholders/match"
    for body in (
        {"citations": ["§ 26-51-201"], "subjects": ["Taxes & Revenue"]},
        {"text": "An act concerning taxation under Arkansas Code § 26-51-201."},
        {"citations": ["26-51-201"], "text": "An act concerning taxes."},
    ):
        assert (await api.post(match, json=body, headers=headers)).json() == {
            "impacted_stakeholders": expected
        }
    assert (await api.post(match, json={})).json() == {"impacted_stakeholders": []}
    assert (await api.get(path + "/stakeholders?limit=0")).status_code == 422
    assert (await api.get(f"/api/bills/{uuid4()}/stakeholders")).status_code == 404

    # An AR location with a stale source identity, or a non-AR bill with the
    # same measure number and taxonomy, must not suggest an Arkansas code match.
    version.pdf_url = "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB9001.pdf"
    await db.flush()
    assert (await api.get(path + "/stakeholders")).json()["impacted_stakeholders"][0][
        "matched_via"
    ] == "subject"
    foreign, _ = await seed_bill(db, "MS")
    assert (await api.get(f"/api/bills/{foreign.id}/stakeholders")).json()[
        "impacted_stakeholders"
    ] == []


async def test_default_cap_and_deterministic_ties(db, api):
    for i in reversed(range(31)):
        db.add(
            StakeholderRegistration(
                source_key=str(i),
                name=f"Association {i:02}",
                kind="association",
                subjects=["Agriculture & Forestry"],
            )
        )
    await db.flush()
    for query, count in [("", 25), ("?limit=30", 30)]:
        response = await api.post(
            "/api/stakeholders/match" + query, json={"subjects": ["agriculture"]}
        )
        assert [m["name"] for m in response.json()["impacted_stakeholders"]] == [
            f"Association {i:02}" for i in range(count)
        ]


async def test_verified_witnesses_rank_first_and_stay_with_their_bill(db, api, monkeypatch):
    # Exercise the service boundary with the media router and its real ORM tables
    # in a separate transactional schema. No production media connection needed.
    media_src = Path(__file__).resolve().parents[3] / "modules/media/src"
    if not media_src.exists():
        pytest.skip("standalone repo: sibling modules/media not present")
    monkeypatch.syspath_prepend(str(media_src))
    from legtrack_media import auth, models
    from legtrack_media.api import bill_witnesses
    from legtrack_media.db import get_session as media_session

    bill, _ = await seed_bill(db)
    committee = Committee(session_id=bill.session_id, name="House Test Committee")
    db.add(committee)
    await db.flush()
    date = datetime(2025, 2, 1, tzinfo=UTC)
    meeting = ScheduledMeeting(
        arkleg_meeting_id=uuid4().hex, committee_id=committee.id, meeting_date=date
    )
    db.add_all(
        [
            meeting,
            CommitteeAgenda(committee_id=committee.id, meeting_date=date, bill_id=bill.id),
            StakeholderRegistration(
                name="Test Agency",
                kind="agency",
                source_key="agency",
                subjects=["Taxation & Revenue"],
            ),
        ]
    )
    await db.flush()

    media = FastAPI()
    media.include_router(bill_witnesses.router, prefix="/internal")
    settings = SimpleNamespace(media_api_url="http://media", media_api_internal_token="test-only")
    monkeypatch.setattr(stakeholders, "get_settings", lambda: settings)
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    async with AsyncSession(db.bind) as mdb:
        schema = "witness_" + uuid4().hex
        await mdb.execute(text(f"CREATE SCHEMA {schema}"))
        await mdb.execute(text(f"SET LOCAL search_path TO {schema}"))
        conn = await mdb.connection()
        tables = [
            model.__table__
            for model in (
                models.Hearing,
                models.HearingChapter,
                models.HearingMoment,
                models.ExternalSpeaker,
                models.TranscriptSegment,
                models.TranscriptTurn,
                models.SpeakerConfirmation,
            )
        ]
        await conn.run_sync(lambda sync: models.Base.metadata.create_all(sync, tables=tables))
        media.dependency_overrides[media_session] = lambda: mdb
        hearing = models.Hearing(platform_scheduled_meeting_id=meeting.id)
        mdb.add(hearing)
        await mdb.flush()
        mdb.add_all(
            [
                models.HearingChapter(
                    hearing_id=hearing.id,
                    idx=i,
                    offset_s=i * 10,
                    label=number,
                    bill=number,
                    source="manual",
                )
                for i, number in enumerate(("HB9001", "HB9002"))
            ]
        )
        for i, (name, start, method, legislator) in enumerate(
            [
                ("Test Witness", 100, "manual", None),
                ("Test Witness", 200, "manual", None),
                ("Test Legislator", 300, "manual", uuid4()),
                ("Automatic", 400, "speaker_v2", None),
                ("Bulk", 500, "manual", None),
                ("Other Bill", 10_000, "manual", None),
            ]
        ):
            speaker = await mdb.scalar(
                select(models.ExternalSpeaker).where(models.ExternalSpeaker.display_name == name)
            )
            if speaker is None:
                speaker = models.ExternalSpeaker(
                    display_name=name, display_name_normalized=name.casefold()
                )
                mdb.add(speaker)
                await mdb.flush()
            mdb.add(
                models.TranscriptSegment(
                    hearing_id=hearing.id,
                    idx=i,
                    start_ms=start,
                    end_ms=start + 99,
                    text="Test testimony",
                    external_speaker_id=speaker.id,
                    legislator_id=legislator,
                    source_method=method,
                    diarization_label=str(i),
                )
            )
        # A cited testimony moment can also identify the bill when a recording
        # has no chapters. The current segment must still carry a verified name.
        unchaptered = models.Hearing(platform_scheduled_meeting_id=meeting.id)
        speaker = models.ExternalSpeaker(
            display_name="Moment Witness", display_name_normalized="moment witness"
        )
        mdb.add_all([unchaptered, speaker])
        await mdb.flush()
        mdb.add_all(
            [
                models.TranscriptSegment(
                    hearing_id=unchaptered.id,
                    idx=0,
                    start_ms=0,
                    end_ms=1000,
                    text="Test testimony",
                    external_speaker_id=speaker.id,
                    source_method="manual",
                ),
                models.HearingMoment(
                    hearing_id=unchaptered.id,
                    idx=0,
                    start_ms=0,
                    end_ms=1000,
                    seg_start_idx=0,
                    seg_end_idx=0,
                    title="Test hearing",
                    quote="Test testimony",
                    kind="testimony",
                    source="core",
                    bill=bill.bill_id,
                    external_speaker_id=speaker.id,
                ),
            ]
        )
        mdb.add(
            models.SpeakerConfirmation(
                hearing_id=hearing.id,
                diarization_label="4",
                action="approve",
                acted_by="test",
                detail={"source": "cluster_bulk"},
            )
        )
        await mdb.flush()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=media), base_url="http://media"
        ) as client:
            monkeypatch.setattr(stakeholders, "http_client", lambda: client)
            expected = [
                item("Moment Witness", "witness", "witness", committee=committee.name),
                item("Test Witness", "witness", "witness", committee=committee.name),
                item("Test Agency", "agency", "subject", subject="Taxation & Revenue", clients=[]),
            ]
            for path in (f"/api/bills/{bill.id}", f"/api/bills/{bill.id}/stakeholders"):
                assert (await api.get(path)).json()["impacted_stakeholders"] == expected
            assert (
                await api.post("/api/stakeholders/match", json={"subjects": ["taxation"]})
            ).json() == {"impacted_stakeholders": expected[2:]}
