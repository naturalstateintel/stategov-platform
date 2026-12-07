"""Hearing/committee follower emitters + hearing watch subscriptions.

Covers:
- document_added / document_removed off meeting_document_snapshots diffs,
  fanned to hearing subs, committee subs, and tracked_committees, with the
  no-backfill watcher_since gate.
- agenda_posted for a followed hearing (only when the agenda first appears
  AFTER the follow).
- agenda_changed for followers (not just bill watchers).
- topic_match against meeting_documents.text_content.
- PUT watch-subscriptions accepting item_type='hearing' (uuid or arkleg id).

Seeding via raw asyncpg (auto-commits), emitters run against the conftest
`db` session — same pattern as test_agenda_refetch.py / test_tenant_watch.py.
"""

import datetime
import json
import types
import uuid

import asyncpg
import pytest

from legtrack_platform.api import tenant_watch
from legtrack_platform.workers.alert_events import (
    emit_document_change_events,
    emit_document_topic_match_events,
    emit_hearing_follow_events,
)
from tests.conftest import TEST_DB_DSN

SVC_TOKEN = "svc-test-token"


@pytest.fixture
def svc(monkeypatch):
    """Service token for the sync endpoint (mirrors test_tenant_watch.py)."""
    monkeypatch.setattr(
        tenant_watch,
        "get_settings",
        lambda: types.SimpleNamespace(app_sync_token=SVC_TOKEN),
    )
    return {"x-stateleg-service-token": SVC_TOKEN}

UTC = datetime.UTC


def _docs_json(*labels: str) -> str:
    return json.dumps(
        [
            {"label": lb, "url": f"https://x/{lb.replace(' ', '-')}.pdf", "file_type": "PDF"}
            for lb in labels
        ]
    )


async def _seed_committee_meeting(conn) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    run = uuid.uuid4().hex[:8]
    sess, comm, meet = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
        sess, f"HF{run}", 2026, "regular", "Test Session",
    )
    await conn.execute(
        "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
        "VALUES ($1,$2,$3,$4,$5)",
        comm, sess, f"HF{run}", "Public Health Test Committee", "S",
    )
    await conn.execute(
        "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, committee_id, meeting_date) "
        "VALUES ($1,$2,$3,$4)",
        meet, f"HF{run}", comm,
        datetime.datetime.now(UTC) + datetime.timedelta(days=3),
    )
    return sess, comm, meet


async def _seed_hearing_sub(
    conn, meet: uuid.UUID, *, tenant: str, created_at=None
) -> uuid.UUID:
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tenant_watch_subscriptions "
        "(id, tenant_key, watchlist_id, item_type, jurisdiction, scheduled_meeting_id, created_at) "
        "VALUES ($1,$2,'wl-h','hearing','AR',$3,$4)",
        sid, tenant, meet,
        created_at or datetime.datetime.now(UTC) - datetime.timedelta(hours=1),
    )
    return sid


async def _seed_committee_sub(
    conn, comm: uuid.UUID, *, tenant: str, created_at=None
) -> uuid.UUID:
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tenant_watch_subscriptions "
        "(id, tenant_key, watchlist_id, item_type, jurisdiction, committee_id, created_at) "
        "VALUES ($1,$2,'wl-c','committee','AR',$3,$4)",
        sid, tenant, comm,
        created_at or datetime.datetime.now(UTC) - datetime.timedelta(hours=1),
    )
    return sid


async def _snapshot(conn, meet: uuid.UUID, docs_json: str, *, at=None) -> None:
    await conn.execute(
        "INSERT INTO meeting_document_snapshots (meeting_id, documents, captured_at) "
        "VALUES ($1, $2::jsonb, $3)",
        meet, docs_json, at or datetime.datetime.now(UTC),
    )


async def _events(conn, *, sub_id=None, tenant=None, event_type=None) -> list:
    conds, args = [], []
    if sub_id is not None:
        args.append(sub_id)
        conds.append(f"subscription_item_id = ${len(args)}")
    if tenant is not None:
        args.append(tenant)
        conds.append(f"tenant_key = ${len(args)}")
    if event_type is not None:
        args.append(event_type)
        conds.append(f"event_type = ${len(args)}")
    return await conn.fetch(
        f"SELECT * FROM alert_events WHERE {' AND '.join(conds)} ORDER BY created_at",
        *args,
    )


@pytest.mark.asyncio
async def test_document_changes_fan_to_hearing_and_committee_followers(db) -> None:
    tenant = f"hf_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _sess, comm, meet = await _seed_committee_meeting(conn)
        h_sub = await _seed_hearing_sub(conn, meet, tenant=tenant)
        c_sub = await _seed_committee_sub(conn, comm, tenant=tenant)
        now = datetime.datetime.now(UTC)
        await _snapshot(conn, meet, _docs_json("Exhibit B"), at=now - datetime.timedelta(minutes=30))
        await _snapshot(conn, meet, _docs_json("Exhibit B", "Exhibit C"), at=now)

        await emit_document_change_events(db)
        await db.commit()

        for sid in (h_sub, c_sub):
            rows = await _events(conn, sub_id=sid, event_type="document_added")
            assert len(rows) == 1, f"sub {sid} expected 1 added"
            payload = json.loads(rows[0]["payload"])
            assert payload["document_label"] == "Exhibit C"
            assert payload["change"] == "added"
            assert rows[0]["committee_id"] == comm

        # Idempotent re-run.
        await emit_document_change_events(db)
        await db.commit()
        assert len(await _events(conn, tenant=tenant, event_type="document_added")) == 2

        # Removal: Exhibit B disappears.
        await _snapshot(conn, meet, _docs_json("Exhibit C"), at=now + datetime.timedelta(minutes=5))
        await emit_document_change_events(db)
        await db.commit()
        removed = await _events(conn, tenant=tenant, event_type="document_removed")
        assert len(removed) == 2  # both subs
        assert json.loads(removed[0]["payload"])["document_label"] == "Exhibit B"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_document_changes_no_backfill_for_late_follower(db) -> None:
    """A follower added AFTER a change was detected must not receive it."""
    tenant = f"hf_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _sess, comm, meet = await _seed_committee_meeting(conn)
        now = datetime.datetime.now(UTC)
        await _snapshot(conn, meet, _docs_json("Exhibit B"), at=now - datetime.timedelta(hours=2))
        await _snapshot(conn, meet, _docs_json("Exhibit B", "Exhibit C"), at=now - datetime.timedelta(hours=1))
        # Follow AFTER the diff's detected_at.
        await _seed_hearing_sub(conn, meet, tenant=tenant, created_at=now)

        await emit_document_change_events(db)
        await db.commit()
        assert await _events(conn, tenant=tenant, event_type="document_added") == []
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_tracked_committee_user_gets_document_events(db) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _sess, comm, meet = await _seed_committee_meeting(conn)
        user = uuid.uuid4()
        await conn.execute(
            "INSERT INTO users (id, clerk_user_id, email) VALUES ($1,$2,$3)",
            user, f"clerk_{user.hex[:10]}", f"{user.hex[:8]}@test.local",
        )
        await conn.execute(
            "INSERT INTO tracked_committees (user_id, committee_id, created_at) "
            "VALUES ($1,$2,$3)",
            user, comm, datetime.datetime.now(UTC) - datetime.timedelta(hours=1),
        )
        now = datetime.datetime.now(UTC)
        await _snapshot(conn, meet, _docs_json("A"), at=now - datetime.timedelta(minutes=10))
        await _snapshot(conn, meet, _docs_json("A", "B"), at=now)

        await emit_document_change_events(db)
        await db.commit()
        rows = await conn.fetch(
            "SELECT * FROM alert_events WHERE user_id=$1 AND event_type='document_added'",
            user,
        )
        assert len(rows) == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_hearing_follow_agenda_posted_only_when_new(db) -> None:
    """agenda_posted fires for a followed hearing only when the agenda first
    appears after the follow; a hearing followed with an agenda already
    posted stays quiet."""
    tenant = f"hf_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Case 1: agenda appears after follow.
        _sess, _comm, meet1 = await _seed_committee_meeting(conn)
        sub1 = await _seed_hearing_sub(conn, meet1, tenant=tenant)
        await conn.execute(
            "INSERT INTO agenda_snapshots (meeting_id, bill_ids) VALUES ($1, '[]'::jsonb)",
            meet1,
        )
        # Case 2: agenda existed before follow.
        _sess2, _comm2, meet2 = await _seed_committee_meeting(conn)
        await conn.execute(
            "INSERT INTO agenda_snapshots (meeting_id, bill_ids, captured_at) "
            "VALUES ($1, '[]'::jsonb, $2)",
            meet2, datetime.datetime.now(UTC) - datetime.timedelta(days=1),
        )
        sub2 = await _seed_hearing_sub(conn, meet2, tenant=tenant)

        await emit_hearing_follow_events(db)
        await db.commit()

        assert len(await _events(conn, sub_id=sub1, event_type="agenda_posted")) == 1
        assert await _events(conn, sub_id=sub2, event_type="agenda_posted") == []

        # Idempotent.
        await emit_hearing_follow_events(db)
        await db.commit()
        assert len(await _events(conn, sub_id=sub1, event_type="agenda_posted")) == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_agenda_changed_reaches_followers_not_just_bill_watchers(db) -> None:
    tenant = f"hf_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sess, comm, meet = await _seed_committee_meeting(conn)
        c_sub = await _seed_committee_sub(conn, comm, tenant=tenant)
        bill = uuid.uuid4()
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,'S','SB',77,'Follower test bill')",
            bill, sess, "SB77",
        )
        now = datetime.datetime.now(UTC)
        await conn.execute(
            "INSERT INTO agenda_snapshots (meeting_id, bill_ids, captured_at) "
            "VALUES ($1, '[]'::jsonb, $2)",
            meet, now - datetime.timedelta(minutes=30),
        )
        await conn.execute(
            "INSERT INTO agenda_snapshots (meeting_id, bill_ids, captured_at) "
            "VALUES ($1, $2::jsonb, $3)",
            meet, json.dumps([str(bill)]), now,
        )

        await emit_hearing_follow_events(db)
        await db.commit()

        rows = await _events(conn, sub_id=c_sub, event_type="agenda_changed")
        assert len(rows) == 1
        assert rows[0]["bill_id"] == bill  # bill-keyed → email path applies
        assert json.loads(rows[0]["payload"])["change"] == "added"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_topic_match_against_document_text(db) -> None:
    tenant = f"hf_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _sess, _comm, meet = await _seed_committee_meeting(conn)
        # Term unique per run — the shared test DB keeps prior runs' docs,
        # and a topic sub matches ANY jurisdiction doc extracted after it.
        term = f"medicaid waiver {tenant}"
        sub = uuid.uuid4()
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions "
            "(id, tenant_key, watchlist_id, item_type, jurisdiction, topic_terms, created_at) "
            "VALUES ($1,$2,'wl-t','topic','AR',$3::jsonb,$4)",
            sub, tenant, json.dumps([term, "zz-no-match-term"]),
            datetime.datetime.now(UTC) - datetime.timedelta(hours=1),
        )
        doc = uuid.uuid4()
        await conn.execute(
            "INSERT INTO meeting_documents "
            "(id, meeting_id, label, url, file_type, item_order, text_content, "
            " char_count, extract_status, extracted_at) "
            "VALUES ($1,$2,'Exhibit C DHS',$3,'PDF',1,$4,44,'ok',now())",
            doc, meet, f"https://x/{tenant}/dhs.pdf",
            f"... the Medicaid Waiver {tenant} renewal for FY27 ...",
        )
        # A non-matching doc and a not-yet-extracted doc must not fire.
        await conn.execute(
            "INSERT INTO meeting_documents "
            "(id, meeting_id, label, url, item_order, text_content, extract_status, extracted_at) "
            "VALUES ($1,$2,'Exhibit D','https://x/other.pdf',2,'nothing relevant','ok',now())",
            uuid.uuid4(), meet,
        )

        await emit_document_topic_match_events(db)
        await db.commit()

        rows = await _events(conn, sub_id=sub, event_type="topic_match")
        assert len(rows) == 1
        payload = json.loads(rows[0]["payload"])
        assert payload["source"] == "meeting_document"
        assert payload["matched_terms"] == [term]
        assert payload["document_id"] == str(doc)

        # Idempotent — and the zero-row rerun must return an int (asyncpg
        # reports None rowcount on empty INSERT..SELECT; the orchestrator's
        # %d summary log chokes on None).
        rerun = await emit_document_topic_match_events(db)
        await db.commit()
        assert rerun == 0
        assert len(await _events(conn, sub_id=sub, event_type="topic_match")) == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_put_subscriptions_accepts_hearing_items(endpoint_client, svc) -> None:
    tenant = f"hf_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _sess, _comm, meet = await _seed_committee_meeting(conn)
        arkleg_id = (await conn.fetchrow(
            "SELECT arkleg_meeting_id FROM scheduled_meetings WHERE id=$1", meet
        ))["arkleg_meeting_id"]
    finally:
        await conn.close()

    by_uuid, by_arkleg, bogus = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    r = endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={
            "items": [
                {"id": by_uuid, "watchlist_id": "wl", "item_type": "hearing",
                 "jurisdiction": "AR", "meeting_id": str(meet)},
                {"id": by_arkleg, "watchlist_id": "wl", "item_type": "hearing",
                 "jurisdiction": "AR", "meeting_id": arkleg_id},
                {"id": bogus, "watchlist_id": "wl", "item_type": "hearing",
                 "jurisdiction": "AR", "meeting_id": "00000"},
            ]
        },
        headers=svc,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accepted"] == 2
    assert body["unresolved"] == ["hearing/00000"]

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT id, scheduled_meeting_id FROM tenant_watch_subscriptions "
            "WHERE tenant_key=$1 ORDER BY id", tenant,
        )
        assert {str(r["id"]) for r in rows} == {by_uuid, by_arkleg}
        assert all(r["scheduled_meeting_id"] == meet for r in rows)
    finally:
        await conn.close()
