"""Desk API, projection, reconciliation and reversible schema on real PostgreSQL."""

from __future__ import annotations

import asyncio
import csv
import io
import os
import sys
from datetime import UTC, datetime
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import asyncpg
import pytest
from sqlalchemy import text

from legtrack_platform import auth
from legtrack_platform.config import get_settings
from legtrack_platform.editorial_overlays import EditorialView, merge_view
from legtrack_platform.workers.alert_events import emit_alert_events
from legtrack_platform.workers.arkleg_ingester import _ingest_committee_agendas
from tests.conftest import TEST_DB_DSN, TEST_DB_URL
from tests.test_bills import _seed_bill

API = "/admin/editorial-overlays"
HEAD = "20261202_editorial_overlays"


async def test_migration_round_trip():
    # Run the destructive downgrade in its own database, even on a shared test server.
    name = "editorial_migration_" + uuid4().hex
    admin = await asyncpg.connect(TEST_DB_DSN)
    await admin.execute(f"CREATE DATABASE {name}")
    try:
        url = TEST_DB_URL.rsplit("/", 1)[0] + "/" + name
        conn = await asyncpg.connect(TEST_DB_DSN.rsplit("/", 1)[0] + "/" + name)
        try:
            for direction, rev, exists in [
                ("upgrade", HEAD, True),
                ("downgrade", "20261202_bill_subjects", False),
                ("upgrade", HEAD, True),
            ]:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "alembic",
                    direction,
                    rev,
                    env={**os.environ, "DATABASE_URL": url},
                    stderr=asyncio.subprocess.PIPE,
                )
                _, error = await proc.communicate()
                assert proc.returncode == 0, error.decode()
                assert await conn.fetchval("SELECT version_num FROM alembic_version") == rev
                assert (
                    await conn.fetchval("SELECT to_regclass('editorial_overlay_audit') IS NOT NULL")
                    == exists
                )
        finally:
            await conn.close()
    finally:
        await admin.execute(f"DROP DATABASE {name}")
        await admin.close()


@pytest.fixture
async def seed():
    conn = await asyncpg.connect(TEST_DB_DSN)
    run = uuid4().hex[:8]
    session, bill = uuid4(), uuid4()
    await _seed_bill(conn, sess=session, bill=bill, run=run, measure=f"HB{run[:4]}")
    try:
        yield conn, bill, "T" + run, run
    finally:
        await conn.execute("DELETE FROM sessions WHERE id=$1", session)
        await conn.close()


@pytest.fixture
def managed(monkeypatch, test_user, seed):
    # Stub only verified JWT decoding. Real role, workspace and restriction checks run.
    run = seed[-1]
    subject = test_user.clerk_user_id
    settings = get_settings()
    monkeypatch.setattr(
        settings, "editorial_operator_states", {"a" + run: "AR", "b" + run: "AR", "m" + run: "MS"}
    )

    def claims(token):
        org, role = token.split(".")
        return {
            "sub": subject,
            "o": {"id": org + run, "rol": role, "slg": "Desk " + org},
        }

    monkeypatch.setattr(auth, "verify_claims", claims)
    return lambda org="a", role="operator_admin": {"Authorization": f"Bearer {org}.{role}"}


def create(client, bill, headers, kind="field_override", payload=None, target="bill", **extra):
    return client.post(
        API,
        headers=headers,
        json={
            "jurisdiction": "AR",
            "target_type": target,
            "target_id": str(bill),
            "overlay_kind": kind,
            "payload": payload or {"caption": "Desk caption"},
            **extra,
        },
    )


async def test_crud_isolation_undo_export(endpoint_client, seed, managed):
    c = endpoint_client
    conn, bill, session, _ = seed
    for identity in (managed("a", "member"), managed("a", "admin"), managed("other"), managed("m")):
        denied = create(c, bill, identity)
        assert denied.status_code == 403
        assert denied.headers["cache-control"] == "private, no-store"
    assert create(c, bill, managed(), operator_id="org:b").status_code == 422
    assert create(c, bill, managed("m"), jurisdiction="MS").status_code == 404
    result = create(c, bill, managed(), note="Desk source")
    assert result.status_code == 200, result.text
    row = result.json()
    item = f"{API}/{row['id']}"
    assert create(c, bill, managed()).json()["id"] == row["id"]
    assert (
        c.patch(item, headers=managed(), json={"payload": {"caption": "Edited"}}).status_code == 200
    )
    assert c.patch(item, headers=managed("b"), json={"note": "other"}).status_code == 404
    assert c.delete(item, headers=managed("b")).status_code == 404
    assert not c.get(API, headers=managed("b")).json()
    assert not c.get(API + "/export", headers=managed("b")).json()["overlays"]
    for path in (f"/api/bills/{bill}", f"/api/bills?session_code={session}"):
        for identity, expected in [
            (managed("a", "member"), "Edited"),
            (managed("b"), "An act concerning versions"),
            ({}, "An act concerning versions"),
        ]:
            response = c.get(path, headers=identity)
            assert response.status_code == 200, response.text
            data = response.json()
            view = data["bills"][0] if "bills" in data else data
            assert view["title"] == expected
            if expected == "Edited":
                assert view["editorial_overlay"] == {
                    "id": row["id"],
                    "field": "caption",
                    "value": "Edited",
                    "official_value": "An act concerning versions",
                    "operator_name": "Desk a",
                    "updated_at": view["editorial_overlay"]["updated_at"],
                    "status": "active",
                    "note": None,
                }
                assert response.headers["cache-control"] == "private, no-store"
            else:
                assert view["editorial_overlay"] is None
    assert (
        await conn.fetchval("SELECT title FROM bills WHERE id=$1", bill)
        == "An act concerning versions"
    )
    # Add a second independent field, then undo only the first one.
    subjects = create(c, bill, managed(), payload={"subjects": ["education"]}).json()
    assert len(c.get(f"/api/bills/{bill}", headers=managed()).json()["editorial_overlays"]) == 2
    assert c.delete(item, headers=managed()).json()["status"] == "revoked"
    assert c.delete(item, headers=managed()).json()["status"] == "revoked"
    detail = c.get(f"/api/bills/{bill}", headers=managed()).json()
    assert detail["subjects"] == ["education"] and detail["title"] == "An act concerning versions"
    assert (
        c.patch(
            f"{API}/{subjects['id']}", headers=managed(), json={"status": "revoked"}
        ).status_code
        == 200
    )
    filters = {
        "jurisdiction": "AR",
        "entity_type": "bill",
        "entity_id": str(bill),
        "status": "revoked",
    }
    listed = c.get("/api/operator/overlays", headers=managed(), params=filters).json()
    assert {r["id"] for r in listed} == {row["id"], subjects["id"]}
    export = c.get(API + "/export", headers=managed()).json()
    history = [r for r in export["audit"] if r["overlay_id"] == row["id"]]
    assert [r["action"] for r in history] == ["create", "edit", "edit", "revoke"]
    assert history[-1]["before_json"]["status"] == "active"
    assert history[-1]["after_json"]["status"] == "revoked"
    assert export["audit"][-1]["action"] == "export"
    values = list(
        csv.DictReader(io.StringIO(c.get(API + "/export?format=csv", headers=managed()).text))
    )
    assert {r["record_type"] for r in values} == {"audit", "overlays"}
    with pytest.raises(asyncpg.RaiseError, match="append-only"):
        await conn.execute(
            "DELETE FROM editorial_overlay_audit WHERE overlay_id=$1", UUID(row["id"])
        )


async def test_self_hosted_admin_and_public_read(endpoint_client, seed, monkeypatch):
    _, bill, _, _ = seed
    settings = get_settings()
    monkeypatch.setattr(settings, "admin_api_tokens_json", '{"fixture-token":"desk@example.test"}')
    monkeypatch.setattr(settings, "admin_emails_csv", "desk@example.test")
    create_result = create(endpoint_client, bill, {"X-Admin-Token": "fixture-token"})
    assert create_result.json()["operator_id"] == "local"
    assert endpoint_client.get(f"/api/bills/{bill}").json()["title"] == "Desk caption"
    monkeypatch.setattr(auth, "verify_claims", lambda _: {"sub": "regular-member"})
    assert create(endpoint_client, bill, {"Authorization": "Bearer member"}).status_code == 403


@pytest.mark.parametrize("late", [False, True])
async def test_reconcile_alert_per_recipient(endpoint_client, seed, managed, db, late):
    conn, bill, _, run = seed
    for org in ("a", "b"):
        await conn.execute(
            """INSERT INTO tenant_watch_subscriptions
            (id,tenant_key,item_type,jurisdiction,bill_id) VALUES ($1,$2,'bill','AR',$3)""",
            uuid4(),
            f"org:{org}{run}",
            bill,
        )
    event = {"event_type": "amendment_adopted", "designation": "h1"}
    row = create(endpoint_client, bill, managed(), "manual_event", event).json()
    assert row["canonical_event_key"] == "amendment_adopted:H1"
    assert create(endpoint_client, bill, managed(), "manual_event", event).json()["id"] == row["id"]
    assert await conn.fetchval("SELECT count(*) FROM alert_events WHERE bill_id=$1", bill) == 1
    if late:
        await conn.execute(
            "UPDATE editorial_overlays SET created_at=now()-interval '24 hours 1 second' WHERE id=$1",
            UUID(row["id"]),
        )
    action = uuid4()
    await conn.execute(
        """INSERT INTO bill_actions (id,bill_id,action_date,sequence,chamber,action_description)
        VALUES ($1,$2,now(),1,'H','Amendment #1 was adopted')""",
        action,
        bill,
    )
    for _ in range(2):
        await emit_alert_events(db)
    current = await conn.fetchrow("SELECT * FROM editorial_overlays WHERE id=$1", UUID(row["id"]))
    alerts = await conn.fetch(
        """SELECT tenant_key, event_type FROM alert_events
        WHERE bill_id=$1 AND event_type='action_added'""",
        bill,
    )
    recipients = {r["tenant_key"] for r in alerts}
    assert (
        await conn.fetchval(
            """SELECT payload->>'canonical_event_key' FROM alert_events
        WHERE event_type='action_added' AND tenant_key=$1 AND bill_id=$2""",
            f"org:b{run}",
            bill,
        )
        == "amendment_adopted:H1"
    )
    assert recipients == ({f"org:a{run}", f"org:b{run}"} if late else {f"org:b{run}"})
    if late:
        assert current["status"] == "active" and current["reconciled_at"] is None
    else:
        assert current["status"] == "reconciled" and current["reconciled_at"]
        assert current["reconciled_by_source"] == f"bill_action:{action}"
        assert (
            await conn.fetchval(
                """SELECT count(*) FROM editorial_overlay_audit
            WHERE overlay_id=$1 AND action='reconcile'""",
                UUID(row["id"]),
            )
            == 1
        )
        view = endpoint_client.get(f"/api/bills/{bill}", headers=managed()).json()
        assert view["editorial_overlay"] is None and len(view["actions"]) == 1


async def test_hearing_projection_and_deferral_confirmation(endpoint_client, seed, managed, db):
    conn, bill, session, run = seed
    committee, meeting, agenda = uuid4(), uuid4(), uuid4()
    await conn.execute(
        """INSERT INTO committees (id,session_id,name)
        SELECT $1,id,'Desk committee' FROM sessions WHERE code=$2""",
        committee,
        session,
    )
    await conn.execute(
        """INSERT INTO scheduled_meetings (id,arkleg_meeting_id,committee_id,meeting_date,description)
        VALUES ($1,$2,$3,now()+interval '2 hours','Official hearing')""",
        meeting,
        run,
        committee,
    )
    await conn.execute(
        """INSERT INTO committee_agendas (id,committee_id,meeting_date,bill_id,item_order)
        SELECT $1,committee_id,meeting_date,$3,1 FROM scheduled_meetings WHERE id=$2""",
        agenda,
        meeting,
        bill,
    )
    c = endpoint_client
    assert create(
        c, meeting, managed(), payload={"caption": "Desk hearing"}, target="meeting"
    ).is_success
    defer = create(
        c,
        agenda,
        managed(),
        "status_override",
        {"is_deferred": True, "meeting_id": str(meeting)},
        target="agenda_item",
    )
    assert defer.is_success, defer.text
    for url in (f"/api/hearings/{meeting}", "/api/hearings?limit=200"):
        data = c.get(url, headers=managed()).json()
        if "hearings" in data:
            data = next(h for h in data["hearings"] if h["id"] == str(meeting))
            chip = data["bills"][0]
        else:
            chip = data["agenda"][0]
        assert chip["is_deferred"] and chip["editorial_overlay"]["official_value"] is False
        assert data["description"] == "Desk hearing"
        assert data["editorial_overlay"]["official_value"] == "Official hearing"
    assert (
        await conn.fetchval("SELECT is_deferred FROM committee_agendas WHERE id=$1", agenda)
        is False
    )
    # The normal FTP refresh replaces its rows. Reordering the same bill
    # must keep its overlay target UUID. Roll back this full fixture snapshot.
    when = await conn.fetchval("SELECT meeting_date FROM scheduled_meetings WHERE id=$1", meeting)
    raw = [""] * 15
    raw[1], raw[3], raw[8], raw[9] = "C1", when.isoformat(), "HB12", "9"
    await _ingest_committee_agendas(
        db,
        "|".join(raw),
        lambda *_: committee,
        {"_by_measure": {"HB12": [(None, bill)]}},
        write_snapshots=False,
    )
    assert (
        await db.scalar(
            text("SELECT id FROM committee_agendas WHERE bill_id=:bill"), {"bill": bill}
        )
        == agenda
    )
    await db.rollback()
    await conn.execute("UPDATE committee_agendas SET is_deferred=true WHERE id=$1", agenda)
    await emit_alert_events(db)
    assert (
        c.get(f"/api/hearings/{meeting}", headers=managed()).json()["agenda"][0][
            "editorial_overlay"
        ]
        is None
    )
    assert (
        await conn.fetchval(
            "SELECT reconciled_by_source FROM editorial_overlays WHERE id=$1",
            UUID(defer.json()["id"]),
        )
        == f"committee_agenda:{agenda}"
    )


async def test_committee_vote_key_and_outcome(endpoint_client, seed, managed, db):
    conn, bill, _, _ = seed
    today = datetime.now(ZoneInfo("America/Chicago")).date().isoformat()
    row = create(
        endpoint_client,
        bill,
        managed(),
        "manual_event",
        {
            "motion_type": "do_pass",
            "outcome": "passed",
            "date": today,
            "yeas": 8,
            "nays": 2,
            "named_nays": ["Smith", "Jones"],
        },
    ).json()
    assert row["canonical_event_key"] == f"committee_vote:{today}:do_pass"
    for i, outcome in enumerate(["Do Not Pass", "Do Pass"]):
        await conn.execute(
            """INSERT INTO bill_actions (id,bill_id,action_date,sequence,chamber,action_description)
            VALUES ($1,$2,now(),$3,'H',$4)""",
            uuid4(),
            bill,
            i,
            "Returned by the Committee with the recommendation that it " + outcome,
        )
        await emit_alert_events(db)
        status = await conn.fetchval(
            "SELECT status FROM editorial_overlays WHERE id=$1", UUID(row["id"])
        )
        assert status == ("active" if i == 0 else "reconciled")


def test_merge_is_pure_stable_and_preserves_raw_value():
    now = datetime.now(UTC)
    view = EditorialView(title="Official")
    rows = [
        {
            "id": uuid4(),
            "operator_name": "Newsroom",
            "updated_at": now,
            "status": "active",
            "payload": {"field": "caption", "value": value},
            "overlay_kind": "field_override",
            "note": None,
        }
        for value in ("First desk caption", "Second desk caption")
    ]
    first = merge_view(view, rows)
    assert first == merge_view(view, reversed(rows))
    assert view.title == "Official" and view.editorial_overlay is None
    assert merge_view(view, []) is view
    assert [p.official_value for p in first.editorial_overlays] == ["Official", "Official"]


async def test_status_and_expired_notes(endpoint_client, seed, managed, db):
    conn, bill, _, _ = seed
    c = endpoint_client
    row = create(c, bill, managed(), "status_override", {"disposition": "withdrawn"}).json()
    before = c.get(f"/api/bills/{bill}", headers=managed()).json()
    assert (
        before["disposition"] == "withdrawn"
        and before["editorial_overlay"]["official_value"] == "pending"
    )
    await conn.execute("UPDATE bills SET disposition='withdrawn' WHERE id=$1", bill)
    await emit_alert_events(db)
    assert c.get(f"/api/bills/{bill}", headers=managed()).json()["editorial_overlay"] is None
    assert (
        create(c, bill, managed(), "status_override", {"disposition": "withdrawn"}).json()["id"]
        == row["id"]
    )
    note = create(c, bill, managed(), "editorial_note", {"note": "Chair expects a vote"}).json()
    await conn.execute(
        "UPDATE editorial_overlays SET expires_at=now()-interval '1 second' WHERE id=$1",
        UUID(note["id"]),
    )
    assert c.get(f"/api/bills/{bill}", headers=managed()).json()["editorial_overlay"] is None
    assert (
        c.get(API, headers=managed(), params={"status": "expired", "entity_id": str(bill)}).json()[
            0
        ]["id"]
        == note["id"]
    )


async def test_private_calendar_desk_provenance(endpoint_client, seed, test_user, monkeypatch):
    from icalendar import Calendar

    conn, _, _, run = seed
    meeting = await conn.fetchval(
        """INSERT INTO scheduled_meetings
        (id,arkleg_meeting_id,meeting_date,description) VALUES (gen_random_uuid(),$1,now()+interval '1 day','Official hearing') RETURNING id""",
        run,
    )
    sub = uuid4()
    await conn.execute(
        """INSERT INTO tenant_watch_subscriptions
        (id,tenant_key,item_type,jurisdiction,scheduled_meeting_id) VALUES ($1,$2,'hearing','AR',$3)""",
        sub,
        "user:" + test_user.clerk_user_id,
        meeting,
    )
    settings = get_settings()
    monkeypatch.setattr(settings, "admin_api_tokens_json", '{"fixture":"desk@example.test"}')
    monkeypatch.setattr(settings, "admin_emails_csv", "desk@example.test")
    try:
        assert create(
            endpoint_client,
            meeting,
            {"X-Admin-Token": "fixture"},
            payload={"caption": "Desk hearing"},
            target="meeting",
        ).is_success
        cancelled = create(
            endpoint_client,
            meeting,
            {"X-Admin-Token": "fixture"},
            "status_override",
            {"is_cancelled": True},
            target="meeting",
        )
        assert cancelled.is_success, cancelled.text
        assert (
            await conn.fetchval(
                """SELECT count(*) FROM alert_events WHERE subscription_item_id=$1
            AND payload->>'canonical_event_key'='is_cancelled:true'""",
                sub,
            )
            == 1
        )
        url = endpoint_client.post("/api/me/calendar/feed").json()["url"]

        def event():
            data = Calendar.from_ical(endpoint_client.get(url).content)
            return next(e for e in data.walk("VEVENT") if str(e["UID"]).startswith(str(meeting)))

        assert str(event()["SUMMARY"]) == "Cancelled: Desk hearing"
        desc = str(event()["DESCRIPTION"])
        assert "Desk update · Local desk" in desc and "Official record: Official hearing" in desc
        monkeypatch.setattr(settings, "editorial_operator_states", {})
        assert str(event()["SUMMARY"]) == "Official hearing"
    finally:
        await conn.execute("DELETE FROM user_calendar_links WHERE user_id=$1", test_user.id)
        await conn.execute("DELETE FROM tenant_watch_subscriptions WHERE id=$1", sub)
        await conn.execute("DELETE FROM scheduled_meetings WHERE id=$1", meeting)
