"""Wave 106J-D: End-to-end ArkLeg committee exhibits (DOCS) verification and API parity.

Covers:
1. arkleg_html_calendar: inline modals, standalone /Calendars/Attachments?id=... pages,
   relative URLs, HTML entities (&#x2B;, &amp;), double-space cleanup, Word/PDF/Excel
   file types, exhibits posted before an agenda exists, agenda deduplication across
   + vs %20 encodings, and onclick-only DOCS links.
2. arkleg_ingester + alert_events + notifier: idempotent upsert, https-only URL guard,
   label normalization, late exhibits on past meetings, batched non-spamming
   document_added / document_removed alerts (5 exhibits -> 1 alert row per follower).
3. API parity across committees, hearings (list + detail), calendar (JSON + ICS),
   and org_mail agenda notifications (HTML + plain text, zero em/en dashes).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Annotated

import asyncpg
import icalendar
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from legtrack_platform.auth import get_or_create_user
from legtrack_platform.db import get_session
from legtrack_platform.ics import AR_TZ
from legtrack_platform.main import app
from legtrack_platform.models import User
from legtrack_platform.org_mail import agenda as org_agenda
from legtrack_platform.org_mail import templates as org_templates
from legtrack_platform.workers import arkleg_html_calendar as cal
from legtrack_platform.workers import notifier
from legtrack_platform.workers.alert_events import emit_document_change_events
from legtrack_platform.workers.arkleg_html_calendar import (
    AgendaDiscovery,
    DocumentDiscovery,
)
from legtrack_platform.workers.arkleg_ingester import _upsert_meeting_documents
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

EM_DASH = "\u2014"
EN_DASH = "\u2013"


async def _sql(query: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 1. arkleg_html_calendar: modal + DOCS page + edge cases
# ---------------------------------------------------------------------------


def test_modal_normalizes_entities_double_spaces_file_types_and_agenda_dedupe() -> None:
    agenda_href_pct = (
        "/Home/FTPDocument?path=%2FAssembly%2FMeeting%20Attachments%2F430%2F28142%2F28142.pdf"
    )
    html = f"""
    <div role="row" class="row tableRow">
      <div role="gridcell"><a href="/Committees/Detail?code=430">PUBLIC HEALTH, WELFARE AND LABOR</a></div>
      <div role="gridcell">
        <a id="calendarAgenda58203430" aria-label="Agenda PDF for meeting" href="{agenda_href_pct}">Agenda</a>
        <a href="/Calendars/Attachments?id=58203430" onclick="openModal('attachments', 58203430); return false;">Docs</a>
        <div id="attachments58203430" class="attachmentsModal fadeIn">
          <div class="attachmentsModalList"><ul>
            <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting&#x2B;Attachments%2F430%2F28142%2F28142.pdf">Agenda</a> PDF</li>
            <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting&#x2B;Attachments%2F430%2F28142%2FExhibit&#x2B;B&#x2B;Draft&#x2B;Minutes.pdf">Exhibit B  Draft   Minutes</a> <img alt="pdf"/> PDF</li>
            <li><a href="Home/FTPDocument?path=%2FAssembly%2FMeeting&#x2B;Attachments%2F430%2F28142%2FExhibit&#x2B;C1&#x2B;&#x2B;ISP-2025-115.pdf">Exhibit C1  ISP-2025-115 &amp;amp; Notes</a> PDF</li>
            <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting%20Attachments%2F430%2F28142%2FExhibit%20C1%20%20ISP-2025-115.pdf">Exhibit C1 duplicate encoding</a> PDF</li>
            <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting+Attachments%2F430%2F28142%2FFiscal+Summary.xlsx">Fiscal Summary</a> <img alt="xlsx"/> (XLSX)</li>
            <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting+Attachments%2F430%2F28142%2FDraft+Report.docx"></a> <img alt="docx"/></li>
          </ul></div>
        </div>
      </div>
    </div>
    """
    (disc,) = cal._parse_calendar_html(html)
    assert disc.arkleg_meeting_id == "58203"
    assert disc.agenda_pdf_url == f"https://www.arkleg.state.ar.us{agenda_href_pct}"
    assert disc.attachments_url == "https://www.arkleg.state.ar.us/Calendars/Attachments?id=58203430"

    assert [d.label for d in disc.documents] == [
        "Exhibit B Draft Minutes",
        "Exhibit C1 ISP-2025-115 & Notes",
        "Fiscal Summary",
        "Draft Report",
    ]
    assert [d.file_type for d in disc.documents] == ["PDF", "PDF", "XLSX", "DOCX"]
    assert [d.item_order for d in disc.documents] == [1, 2, 3, 4]
    assert all(d.url.startswith("https://www.arkleg.state.ar.us/Home/FTPDocument") for d in disc.documents)


@pytest.mark.asyncio
async def test_docs_page_fetches_exhibits_before_agenda_and_onclick_fallback(monkeypatch) -> None:
    row_html = """
    <div role="row" class="row tableRow">
      <div role="gridcell"><a href="/Committees/Detail?code=430">PUBLIC HEALTH, WELFARE AND LABOR</a></div>
      <div role="gridcell">
        <a href="#" onclick="openModal('attachments', 58999430); return false;">DOCS</a>
      </div>
    </div>
    """
    (disc,) = cal._parse_calendar_html(row_html)
    assert disc.arkleg_meeting_id == "58999"
    assert disc.agenda_pdf_url is None
    assert disc.documents == ()
    assert disc.attachments_url == "https://www.arkleg.state.ar.us/Calendars/Attachments?id=58999430"

    docs_page_html = """
    <html><body>
      <header><a href="/Home/FTPDocument?path=%2FBills%2FVetoBook.pdf">Veto Book</a></header>
      <div id="meetingBodyWrapper">
        <h3>Agenda Attachments</h3>
        <ul>
          <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting&#x2B;Attachments%2F430%2F28142%2FExhibit&#x2B;C1&#x2B;&#x2B;ISP-2025-115.pdf">Exhibit C1  ISP-2025-115</a> PDF</li>
          <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting&#x2B;Attachments%2F430%2F28142%2FExhibit&#x2B;C2&#x2B;&#x2B;ISP-2025-116.docx">Exhibit C2  ISP-2025-116</a></li>
        </ul>
        <div class="extra">
          <a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting+Attachments%2F430%2F28142%2FExhibit+C3++ISP-2025-117.xlsx">Exhibit C3  ISP-2025-117</a>
        </div>
      </div>
    </body></html>
    """

    class FakeResp:
        text = docs_page_html

    async def fake_get(url: str, **_kw):
        assert url == disc.attachments_url
        return FakeResp()

    monkeypatch.setattr(cal, "_get_with_retry", fake_get)
    (filled,) = await cal.fill_attachments([disc])
    assert filled.agenda_pdf_url is None
    assert [(d.label, d.file_type) for d in filled.documents] == [
        ("Exhibit C1 ISP-2025-115", "PDF"),
        ("Exhibit C2 ISP-2025-116", "DOCX"),
        ("Exhibit C3 ISP-2025-117", "XLSX"),
    ]
    assert all("VetoBook" not in d.url for d in filled.documents)


@pytest.mark.asyncio
async def test_fill_attachments_failure_preserves_agenda_row(monkeypatch) -> None:
    row = AgendaDiscovery(
        arkleg_meeting_id="58203",
        agenda_pdf_url="https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2F28142.pdf",
        attachments_url="https://www.arkleg.state.ar.us/Calendars/Attachments?id=58203430",
    )

    async def boom(*_a, **_kw):
        raise TimeoutError("transient")

    monkeypatch.setattr(cal, "_get_with_retry", boom)
    (out,) = await cal.fill_attachments([row])
    assert out.agenda_pdf_url == row.agenda_pdf_url
    assert out.documents == ()


# ---------------------------------------------------------------------------
# 2. Ingester upsert + batched non-spamming document alerts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upsert_normalizes_labels_filters_non_https_and_batches_alerts(db) -> None:
    run = uuid.uuid4().hex[:8]
    sess_id, comm_id, meet_id, sub_id = (
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
    )
    arkleg_mid = f"WJ{run}"
    tenant = f"org_exhibit_{run}"
    now = datetime.now(UTC)

    await _sql(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1,$2,2026,'regular','Test Session','AR')",
        sess_id,
        f"WJ{run}",
    )
    await _sql(
        "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
        "VALUES ($1,$2,$3,'Public Health, Welfare and Labor Committee - Senate','S')",
        comm_id,
        sess_id,
        f"W{run[:5]}",
    )
    await _sql(
        "INSERT INTO scheduled_meetings "
        "(id, arkleg_meeting_id, committee_id, meeting_date, is_legislative) "
        "VALUES ($1,$2,$3,$4,true)",
        meet_id,
        arkleg_mid,
        comm_id,
        now + timedelta(days=2),
    )
    await _sql(
        "INSERT INTO tenant_watch_subscriptions "
        "(id, tenant_key, watchlist_id, item_type, jurisdiction, committee_id, created_at) "
        "VALUES ($1,$2,'wl-main','committee','AR',$3,$4)",
        sub_id,
        tenant,
        comm_id,
        now - timedelta(hours=2),
    )

    # Seed baseline snapshot with 1 initial exhibit (created earlier).
    base_url = f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2F{run}%2F"
    await _upsert_meeting_documents(
        db,
        {
            arkleg_mid: (
                DocumentDiscovery(
                    label="Exhibit A  Initial  Brief &amp; Summary",
                    url=f"{base_url}Exhibit+A.pdf",
                    file_type="pdf",
                    item_order=1,
                ),
                # Non-https URL must be rejected defensively.
                DocumentDiscovery(
                    label="Bad Link",
                    url="javascript:alert(1)",
                    file_type="PDF",
                    item_order=2,
                ),
                # HTTP link must be rejected defensively.
                DocumentDiscovery(
                    label="Plain HTTP",
                    url="http://example.org/insecure.pdf",
                    file_type="PDF",
                    item_order=3,
                ),
            )
        },
    )
    await db.commit()

    stored = await _sql(
        "SELECT label, url, file_type, extract_status FROM meeting_documents "
        "WHERE meeting_id = $1 ORDER BY item_order",
        meet_id,
    )
    assert len(stored) == 1
    assert stored[0]["label"] == "Exhibit A Initial Brief & Summary"
    assert stored[0]["url"].startswith("https://")
    assert stored[0]["file_type"] == "PDF"
    assert stored[0]["extract_status"] == "pending"

    # Now 5 new exhibits appear together (plus a +/%20 duplicate and an XLSX file).
    await _upsert_meeting_documents(
        db,
        {
            arkleg_mid: (
                DocumentDiscovery("Exhibit A Initial Brief & Summary", f"{base_url}Exhibit+A.pdf", "PDF", 1),
                DocumentDiscovery("Exhibit B  Draft Minutes", f"{base_url}Exhibit+B.pdf", "PDF", 2),
                DocumentDiscovery("Exhibit C1  ISP-2025-115", f"{base_url}Exhibit+C1++ISP-2025-115.pdf", "PDF", 3),
                DocumentDiscovery("Exhibit C1 dup", f"{base_url}Exhibit%20C1%20%20ISP-2025-115.pdf", "PDF", 4),
                DocumentDiscovery("Exhibit C2  ISP-2025-116", f"{base_url}Exhibit+C2++ISP-2025-116.pdf", "PDF", 5),
                DocumentDiscovery("Exhibit C3  ISP-2025-117", f"{base_url}Exhibit+C3++ISP-2025-117.pdf", "PDF", 6),
                DocumentDiscovery("Exhibit D  Budget Sheet", f"{base_url}Exhibit+D.xlsx", "XLSX", 7),
            )
        },
    )
    await db.commit()

    stored2 = await _sql(
        "SELECT label, file_type, extract_status FROM meeting_documents "
        "WHERE meeting_id = $1 ORDER BY item_order",
        meet_id,
    )
    assert len(stored2) == 6
    assert [r["label"] for r in stored2] == [
        "Exhibit A Initial Brief & Summary",
        "Exhibit B Draft Minutes",
        "Exhibit C1 ISP-2025-115",
        "Exhibit C2 ISP-2025-116",
        "Exhibit C3 ISP-2025-117",
        "Exhibit D Budget Sheet",
    ]
    assert stored2[-1]["extract_status"] == "skipped"  # XLSX

    # Emit document alerts: 5 added exhibits MUST create ONE row (not 5!).
    await emit_document_change_events(db)
    await db.commit()

    events = await _sql(
        "SELECT event_type, payload FROM alert_events "
        "WHERE subscription_item_id = $1 AND event_type = 'document_added'",
        sub_id,
    )
    assert len(events) == 1, f"Expected 1 batched alert row, got {len(events)}"
    payload = json.loads(events[0]["payload"])
    assert payload["document_count"] == 5
    assert len(payload["documents"]) == 5
    assert "(+4 more)" in payload["document_label"]

    # Idempotent re-run creates no duplicate rows.
    await emit_document_change_events(db)
    await db.commit()
    events_again = await _sql(
        "SELECT id FROM alert_events "
        "WHERE subscription_item_id = $1 AND event_type = 'document_added'",
        sub_id,
    )
    assert len(events_again) == 1

    # Notifier renders the batched row as one clean multi-document item with zero em/en dashes.
    row_obj = SimpleNamespace(
        event_type="document_added",
        payload=payload,
        committee_name=payload["committee_name"],
        chamber="S",
        bill_id=None,
        bill_number=None,
        bill_title=None,
        bill_session=None,
        bill_url=None,
    )
    subj, head, _short_head = notifier._meeting_document_parts(row_obj, "document_added")
    assert "5 new documents" in subj
    assert "5 new documents posted" in head
    assert EM_DASH not in subj and EN_DASH not in subj
    assert EM_DASH not in head and EN_DASH not in head
    item = notifier._digest_item(row_obj, "document_added")
    assert len(item["documents"]) == 5

    # Removing 3 exhibits in one diff also batches into ONE document_removed row.
    await _upsert_meeting_documents(
        db,
        {
            arkleg_mid: (
                DocumentDiscovery("Exhibit A Initial Brief & Summary", f"{base_url}Exhibit+A.pdf", "PDF", 1),
                DocumentDiscovery("Exhibit B Draft Minutes", f"{base_url}Exhibit+B.pdf", "PDF", 2),
                DocumentDiscovery("Exhibit D Budget Sheet", f"{base_url}Exhibit+D.xlsx", "XLSX", 3),
            )
        },
    )
    await db.commit()
    await emit_document_change_events(db)
    await db.commit()
    removed_events = await _sql(
        "SELECT payload FROM alert_events "
        "WHERE subscription_item_id = $1 AND event_type = 'document_removed'",
        sub_id,
    )
    assert len(removed_events) == 1
    rem_payload = json.loads(removed_events[0]["payload"])
    assert rem_payload["document_count"] == 3
    assert len(rem_payload["documents"]) == 3


# ---------------------------------------------------------------------------
# 3. API parity: committees, hearings (list + detail), calendar (JSON + ICS)
# ---------------------------------------------------------------------------


async def _seed_committee_with_exhibits():
    run = uuid.uuid4().hex[:8]
    sess_id = uuid.uuid4()
    comm_id = uuid.uuid4()
    upcoming_id = uuid.uuid4()
    recent_id = uuid.uuid4()
    bill_id = uuid.uuid4()
    code = f"C{run[:4]}"
    now = datetime.now(UTC)
    upcoming_dt = now + timedelta(days=11)
    recent_dt = now - timedelta(days=2)

    await _sql(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1,$2,2026,'regular','Exhibit Parity Session','AR')",
        sess_id,
        f"EX{run}",
    )
    comm_name = f"Public Health Parity {run} Committee - Senate"
    await _sql(
        "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
        "VALUES ($1,$2,$3,$4,'S')",
        comm_id,
        sess_id,
        code,
        comm_name,
    )
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,$3,'S','SB',101,'An act concerning health parity')",
        bill_id,
        sess_id,
        f"SB{run[:4]}",
    )
    agenda_url = f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2F{run}%2F28142.pdf"
    await _sql(
        "INSERT INTO scheduled_meetings "
        "(id, arkleg_meeting_id, committee_id, meeting_date, location, description, "
        " is_legislative, agenda_pdf_url) "
        "VALUES ($1,$2,$3,$4,'Room A, MAC',$5,true,$6)",
        upcoming_id,
        f"UP{run}",
        comm_id,
        upcoming_dt,
        comm_name.upper(),
        agenda_url,
    )
    await _sql(
        "INSERT INTO scheduled_meetings "
        "(id, arkleg_meeting_id, committee_id, meeting_date, location, description, "
        " is_legislative, agenda_pdf_url) "
        "VALUES ($1,$2,$3,$4,'Room A, MAC',$5,true,$6)",
        recent_id,
        f"RC{run}",
        comm_id,
        recent_dt,
        comm_name.upper(),
        agenda_url,
    )
    # Two agenda snapshots on upcoming meeting so /agenda-changes returns it.
    await _sql(
        "INSERT INTO agenda_snapshots (meeting_id, bill_ids, captured_at) "
        "VALUES ($1, '[]'::jsonb, $2), ($1, $3::jsonb, $4)",
        upcoming_id,
        now - timedelta(hours=2),
        json.dumps([str(bill_id)]),
        now - timedelta(minutes=10),
    )

    doc1_id, doc2_id, doc3_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    doc1_url = (
        f"https://www.arkleg.state.ar.us/Home/FTPDocument"
        f"?path=%2FAssembly%2FMeeting+Attachments%2F430%2F{run}%2FExhibit+B+Draft+Minutes.pdf"
    )
    doc2_url = (
        f"https://www.arkleg.state.ar.us/Home/FTPDocument"
        f"?path=%2FAssembly%2FMeeting+Attachments%2F430%2F{run}%2FExhibit+C1+ISP-2025-115.pdf"
    )
    doc3_url = (
        f"https://www.arkleg.state.ar.us/Home/FTPDocument"
        f"?path=%2FAssembly%2FMeeting+Attachments%2F430%2F{run}%2FLate+Exhibit+Draft+Minutes.pdf"
    )
    await _sql(
        "INSERT INTO meeting_documents "
        "(id, meeting_id, label, url, file_type, item_order, extract_status, object_key) "
        "VALUES "
        "($1,$2,'Exhibit B Draft Minutes',$3,'PDF',1,'ok','hearing-documents/x/1.pdf'), "
        "($4,$2,'Exhibit C1 ISP-2025-115',$5,'PDF',2,'pending',NULL), "
        "($6,$7,'Late Exhibit Draft Minutes',$8,'PDF',1,'ok',NULL)",
        doc1_id,
        upcoming_id,
        doc1_url,
        doc2_id,
        doc2_url,
        doc3_id,
        recent_id,
        doc3_url,
    )
    return {
        "run": run,
        "comm_id": comm_id,
        "comm_code": code,
        "comm_slug": f"public-health-parity-{run}",
        "upcoming_id": upcoming_id,
        "upcoming_arkleg_id": f"UP{run}",
        "upcoming_dt": upcoming_dt,
        "recent_id": recent_id,
        "doc1_id": doc1_id,
        "doc1_url": doc1_url,
        "doc2_url": doc2_url,
        "doc3_url": doc3_url,
        "agenda_url": agenda_url,
    }


@pytest.mark.asyncio
async def test_committees_hearings_and_calendar_api_return_exhibits(endpoint_client) -> None:
    seed = await _seed_committee_with_exhibits()

    # 1. GET /api/committees/{slug}, by code, and by UUID
    for ref in (seed["comm_slug"], seed["comm_code"], str(seed["comm_id"])):
        r = endpoint_client.get(f"/api/committees/{ref}")
        assert r.status_code == 200, f"ref={ref}: {r.text}"
        body = r.json()
        assert body["id"] == str(seed["comm_id"])
        assert len(body["upcoming_meetings"]) == 1
        assert len(body["recent_meetings"]) == 1
        up = body["upcoming_meetings"][0]
        assert up["id"] == str(seed["upcoming_id"])
        assert up["agenda_pdf_url"] == seed["agenda_url"]
        assert up["document_count"] == 2
        assert [d["label"] for d in up["documents"]] == [
            "Exhibit B Draft Minutes",
            "Exhibit C1 ISP-2025-115",
        ]
        assert up["documents"][0]["url"] == seed["doc1_url"]
        assert up["documents"][0]["file_type"] == "PDF"
        assert up["documents"][0]["posted_at"] is not None
        assert up["documents"][0]["archived"] is True
        assert up["documents"][0]["file_url"] == (
            f"/api/hearings/{seed['upcoming_id']}/documents/{seed['doc1_id']}/file"
        )
        rc = body["recent_meetings"][0]
        assert rc["document_count"] == 1
        assert rc["documents"][0]["url"] == seed["doc3_url"]

    # 2. GET /api/committees/{id}/agenda-changes includes documents too
    ac = endpoint_client.get(f"/api/committees/{seed['comm_id']}/agenda-changes")
    assert ac.status_code == 200, ac.text
    changes = ac.json()["changes"]
    assert len(changes) == 1
    assert changes[0]["document_count"] == 2
    assert len(changes[0]["documents"]) == 2

    # 3. GET /api/hearings (list) AND GET /api/hearings/{id} (detail) both include documents
    up_day = seed["upcoming_dt"].astimezone(AR_TZ).date().isoformat()
    hlist = endpoint_client.get("/api/hearings", params={"on_date": up_day, "limit": 200})
    assert hlist.status_code == 200, hlist.text
    match = next(
        h for h in hlist.json()["hearings"] if h["id"] == str(seed["upcoming_id"])
    )
    assert match["document_count"] == 2
    assert [d["label"] for d in match["documents"]] == [
        "Exhibit B Draft Minutes",
        "Exhibit C1 ISP-2025-115",
    ]
    assert match["documents"][0]["posted_at"] is not None

    hdetail = endpoint_client.get(f"/api/hearings/{seed['upcoming_arkleg_id']}")
    assert hdetail.status_code == 200, hdetail.text
    hd = hdetail.json()
    assert hd["document_count"] == 2
    assert len(hd["documents"]) == 2
    assert hd["documents"][1]["url"] == seed["doc2_url"]

    # 4. GET /api/calendar/meetings returns exhibits + counts for #/calendar
    cal_resp = endpoint_client.get(
        "/api/calendar/meetings", params={"from": up_day, "to": up_day}
    )
    assert cal_resp.status_code == 200, cal_resp.text
    cal_match = next(
        m for m in cal_resp.json()["meetings"] if m["id"] == str(seed["upcoming_id"])
    )
    assert cal_match["document_count"] == 2
    assert [d["url"] for d in cal_match["documents"]] == [
        seed["doc1_url"],
        seed["doc2_url"],
    ]


@pytest.mark.asyncio
async def test_me_calendar_meetings_and_ics_include_exhibits() -> None:
    seed = await _seed_committee_with_exhibits()
    uid = uuid.uuid4()
    clerk = f"user_w106j_{uid.hex[:10]}"
    await _sql(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1,$2,$3)",
        uid,
        clerk,
        f"{clerk}@example.org",
    )
    await _sql(
        "INSERT INTO tracked_committees (user_id, committee_id) VALUES ($1,$2)",
        uid,
        seed["comm_id"],
    )

    async def _session_dep():
        engine = create_async_engine(TEST_DB_URL, future=True)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as s:
                yield s
        finally:
            await engine.dispose()

    async def _user_dep(s: Annotated[AsyncSession, Depends(get_session)]) -> User:
        return (await s.execute(select(User).where(User.clerk_user_id == clerk))).scalar_one()

    app.dependency_overrides[get_session] = _session_dep
    app.dependency_overrides[get_or_create_user] = _user_dep
    try:
        client = TestClient(app)
        me_cal = client.get("/api/me/calendar/meetings")
        assert me_cal.status_code == 200, me_cal.text
        mine_item = next(
            m for m in me_cal.json()["meetings"] if m["id"] == str(seed["upcoming_id"])
        )
        assert mine_item["document_count"] == 2
        assert "Following" in mine_item["reasons"]
        assert mine_item["documents"][0]["label"] == "Exhibit B Draft Minutes"

        feed_url = client.post("/api/me/calendar/feed").json()["url"]
        token = feed_url.rsplit("/", 1)[1][:-4]
        ics_resp = client.get(f"/api/calendar/{token}.ics")
        assert ics_resp.status_code == 200
        assert EM_DASH not in ics_resp.text and EN_DASH not in ics_resp.text
        parsed = icalendar.Calendar.from_ical(ics_resp.content)
        ev = next(
            e
            for e in parsed.walk("VEVENT")
            if str(e["UID"]).startswith(str(seed["upcoming_id"]))
        )
        desc = str(ev["DESCRIPTION"])
        assert "Exhibits (2):" in desc
        assert "Exhibit B Draft Minutes" in desc
        assert seed["doc1_url"] in desc
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_or_create_user, None)


# ---------------------------------------------------------------------------
# 4. org_mail/agenda.py + templates.py: exhibits in agenda notification emails
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_org_mail_agenda_includes_direct_exhibit_pdf_links(db) -> None:
    run = uuid.uuid4().hex[:8]
    sess_id, comm_id, bill_id, meet_id, sub_id = (
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
    )
    owner_key = f"user:clerk_mail_{run}"
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    meeting_dt = datetime(2027, 1, 21, 15, 0, tzinfo=UTC)
    agenda_url = f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2F{run}%2F28142.pdf"
    ex1_url = f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2F{run}%2FExhibit+B.pdf"
    ex2_url = f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2F{run}%2FExhibit+C1.pdf"

    await _sql(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1,$2,2027,'regular','2027 Regular','AR')",
        sess_id,
        f"M{run[:6]}",
    )
    await _sql(
        "INSERT INTO committees (id, session_id, name, chamber) "
        "VALUES ($1,$2,'Public Health, Welfare and Labor','S')",
        comm_id,
        sess_id,
    )
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,$3,'S','SB',201,'An act concerning campus health')",
        bill_id,
        sess_id,
        f"SB{run[:4]}",
    )
    await _sql(
        "INSERT INTO scheduled_meetings "
        "(id, arkleg_meeting_id, committee_id, meeting_date, location, agenda_pdf_url) "
        "VALUES ($1,$2,$3,$4,'Room A, MAC',$5)",
        meet_id,
        f"ML{run}",
        comm_id,
        meeting_dt,
        agenda_url,
    )
    await _sql(
        "INSERT INTO meeting_documents "
        "(id, meeting_id, label, url, file_type, item_order) VALUES "
        "($1,$2,'Exhibit B Draft Minutes',$3,'PDF',1), "
        "($4,$2,'Exhibit C1 ISP-2025-115',$5,'PDF',2)",
        uuid.uuid4(),
        meet_id,
        ex1_url,
        uuid.uuid4(),
        ex2_url,
    )
    await _sql(
        "INSERT INTO tenant_watch_subscriptions "
        "(id, tenant_key, watchlist_id, item_type, bill_id, jurisdiction) "
        "VALUES ($1,$2,'wl-health','bill',$3,'AR')",
        sub_id,
        owner_key,
        bill_id,
    )
    await _sql(
        "INSERT INTO alert_events "
        "(tenant_key, subscription_item_id, bill_id, committee_id, event_type, payload, created_at) "
        "VALUES ($1,$2,$3,$4,'agenda_changed',$5::jsonb,$6)",
        owner_key,
        sub_id,
        bill_id,
        comm_id,
        json.dumps(
            {
                "change": "added",
                "meeting_id": str(meet_id),
                "committee_name": "Public Health, Welfare and Labor",
                "meeting_date": meeting_dt.isoformat(),
                "position_on_agenda": 2,
            }
        ),
        now - timedelta(minutes=15),
    )

    hits = await org_agenda.agenda_hits(
        db,
        [owner_key],
        now - timedelta(hours=3),
        now,
        datetime(2027, 1, 20, 6, 0, tzinfo=UTC),
    )
    assert len(hits) == 1
    item = hits[0].item
    assert item.agenda_url == agenda_url
    assert [(d.label, d.url) for d in item.documents] == [
        ("Exhibit B Draft Minutes", ex1_url),
        ("Exhibit C1 ISP-2025-115", ex2_url),
    ]

    # Render email and verify direct official links + zero em/en dashes + https guard.
    item.documents.append(
        org_templates.AgendaDocument("Unsafe Link", "javascript:alert(1)", "PDF")
    )
    rendered = org_templates.agenda_email(
        [org_templates.AgendaGroup("wl-health", "Health Watch", [item])],
        to="reader@example.org",
        org_name="Example Org",
        change_url="https://app.stategov.io/#/amendment-alerts?list=wl-health",
        change_note=None,
    )
    assert ex1_url in rendered.html and ex2_url in rendered.html
    assert "Exhibit B Draft Minutes" in rendered.html
    assert "Exhibit C1 ISP-2025-115" in rendered.html
    assert "javascript:" not in rendered.html
    assert ex1_url in rendered.text and ex2_url in rendered.text
    assert "Exhibit: Exhibit B Draft Minutes" in rendered.text
    assert "javascript:" not in rendered.text
    assert EM_DASH not in rendered.subject and EN_DASH not in rendered.subject
    assert EM_DASH not in rendered.html and EN_DASH not in rendered.html
    assert EM_DASH not in rendered.text and EN_DASH not in rendered.text
