"""GET /api/tenants/{key}/changes — the firm change feed the MCP reads.

Covers: the read-only feed token (and that the app-sync token does NOT open
it), tenant isolation, the watching counts that tell "no watch list" apart
from "nothing changed", baseline hiding, newest-first paging, filters, and
the source links echoed from the payload.
"""

import json
import types
import uuid

import asyncpg
import pytest

from legtrack_platform.api import tenant_changes
from tests.conftest import TEST_DB_DSN

FEED_TOKEN = "feed-test-token"
SYNC_TOKEN = "sync-test-token"

# This module owns bill numbers 2_100_000_000..2_139_999_999 (int4-safe, clear
# of test_tenant_watch's 1_xxx and test_watch_term_boundaries' 2_0xx ranges).
_MODULE_BASE = 2_100_000_000
_MODULE_SPAN = 40_000_000


@pytest.fixture
def feed(monkeypatch):
    monkeypatch.setattr(
        tenant_changes,
        "get_settings",
        lambda: types.SimpleNamespace(
            tenant_feed_token=FEED_TOKEN, app_sync_token=SYNC_TOKEN
        ),
    )
    return {"x-stateleg-feed-token": FEED_TOKEN}


async def _seed_session(conn) -> uuid.UUID:
    row = await conn.fetchrow(
        "SELECT id FROM sessions WHERE code='2025R' AND jurisdiction='AR'"
    )
    if row:
        return row["id"]
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1, '2025R', 2025, 'regular', '2025R Session', 'AR')",
        sid,
    )
    return sid


async def _seed_bill(conn, run: str, title: str) -> tuple[uuid.UUID, str]:
    sid = await _seed_session(conn)
    number = _MODULE_BASE + int(run, 16) % _MODULE_SPAN
    measure = f"HB{number}"
    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, "
        " title, disposition) VALUES ($1, $2, $3, 'H', 'HB', $4, $5, 'pending')",
        bid, sid, measure, number, title,
    )
    return bid, measure


async def _seed_committee(conn, run: str) -> uuid.UUID:
    sid = await _seed_session(conn)
    cid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1, $2, $3, 'H')",
        cid, sid, f"TC Committee {run}",
    )
    return cid


async def _watch(conn, tenant, item_type, *, bill=None, committee=None, terms=None):
    sub = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tenant_watch_subscriptions "
        " (id, tenant_key, watchlist_id, item_type, jurisdiction, bill_id, committee_id, topic_terms) "
        "VALUES ($1, $2, 'wl-1', $3, 'AR', $4, $5, $6::jsonb)",
        sub, tenant, item_type, bill, committee,
        json.dumps(terms) if terms is not None else None,
    )
    return sub


async def _event(conn, tenant, event_type, payload, *, bill=None, committee=None, sub=None):
    await conn.execute(
        "INSERT INTO alert_events "
        " (id, tenant_key, subscription_item_id, bill_id, committee_id, event_type, payload) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)",
        uuid.uuid4(), tenant, sub, bill, committee, event_type, json.dumps(payload),
    )


def _get(client, tenant, headers, **params):
    return client.get(f"/api/tenants/{tenant}/changes", headers=headers, params=params)


# ── Auth ───────────────────────────────────────────────────────────────────


def test_unconfigured_feed_503(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        tenant_changes,
        "get_settings",
        lambda: types.SimpleNamespace(tenant_feed_token="", app_sync_token=SYNC_TOKEN),
    )
    r = _get(endpoint_client, "t1", {"x-stateleg-feed-token": "anything"})
    assert r.status_code == 503


def test_wrong_or_missing_feed_token_403(endpoint_client, feed):
    assert _get(endpoint_client, "t1", {"x-stateleg-feed-token": "wrong"}).status_code == 403
    assert _get(endpoint_client, "t1", {}).status_code == 403


def test_app_sync_token_does_not_open_the_feed(endpoint_client, feed):
    # The write-capable app token is a different secret on a different header.
    r = _get(endpoint_client, "t1", {"x-stateleg-service-token": SYNC_TOKEN})
    assert r.status_code == 403
    r2 = _get(endpoint_client, "t1", {"x-stateleg-feed-token": SYNC_TOKEN})
    assert r2.status_code == 403


def test_subscriber_keys_are_refused(endpoint_client, feed):
    r = _get(endpoint_client, f"sub:{uuid.uuid4()}", feed)
    assert r.status_code == 404


# ── Feed ───────────────────────────────────────────────────────────────────


def test_no_watch_list_reports_zero(endpoint_client, feed):
    r = _get(endpoint_client, f"tc_empty_{uuid.uuid4().hex[:8]}", feed)
    assert r.status_code == 200
    body = r.json()
    assert body["watching"] == {
        "bills": 0, "committees": 0, "topics": 0, "hearings": 0, "total": 0,
    }
    assert body["events"] == []
    assert body["has_more"] is False
    assert body["next_cursor"] is None


@pytest.mark.asyncio
async def test_feed_is_tenant_scoped_newest_first_and_hides_baselines(endpoint_client, feed):
    run = uuid.uuid4().hex[:8]
    firm = f"tc_firm_{run}"
    other = f"tc_other_{run}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill, measure = await _seed_bill(conn, run, "Feed bill")
        cid = await _seed_committee(conn, run)
        sub = await _watch(conn, firm, "bill", bill=bill)
        await _watch(conn, firm, "committee", committee=cid)
        await _watch(conn, firm, "topic", terms=["medicaid"])
        await _watch(conn, other, "bill", bill=bill)

        await _event(conn, firm, "status_changed", {"baseline": True}, bill=bill, sub=sub)
        await _event(conn, firm, "sponsor_changed", {"change": "added"}, bill=bill, sub=sub)
        await _event(
            conn, firm, "agenda_published",
            {
                "agenda_pdf_url": "https://www.arkleg.state.ar.us/agenda.pdf",
                "committee_name": "TC",
            },
            committee=cid,
        )
        await _event(conn, other, "sponsor_changed", {"change": "other-firm"}, bill=bill)
    finally:
        await conn.close()

    r = _get(endpoint_client, firm, feed)
    assert r.status_code == 200
    body = r.json()
    assert body["watching"] == {
        "bills": 1, "committees": 1, "topics": 1, "hearings": 0, "total": 3,
    }
    # Only this firm's two non-baseline rows, newest first.
    assert [e["event_type"] for e in body["events"]] == ["agenda_published", "sponsor_changed"]
    assert all(e["payload"].get("change") != "other-firm" for e in body["events"])

    agenda, sponsor = body["events"]
    assert agenda["bill"] is None
    assert agenda["committee"]["id"] == str(cid)
    assert agenda["source_links"]["document_url"] == "https://www.arkleg.state.ar.us/agenda.pdf"
    assert sponsor["bill"]["bill_id"] == measure
    assert sponsor["watchlist_id"] == "wl-1"
    assert sponsor["source_links"]["arkleg_bill_url"].startswith(
        "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F"
    )
    assert sponsor["source_links"]["arkleg_bill_url"].endswith(f"%2FPublic%2F{measure}.pdf")
    assert sponsor["source_links"]["platform_bill_api"] == f"/api/bills/{measure}"

    # The other firm sees only its own row.
    other_body = _get(endpoint_client, other, feed).json()
    assert [e["payload"] for e in other_body["events"]] == [{"change": "other-firm"}]
    assert other_body["watching"]["total"] == 1


@pytest.mark.asyncio
async def test_paging_goes_older_and_filters_apply(endpoint_client, feed):
    run = uuid.uuid4().hex[:8]
    firm = f"tc_page_{run}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill, measure = await _seed_bill(conn, run, "Paging bill")
        await _watch(conn, firm, "bill", bill=bill)
        for i in range(3):
            await _event(conn, firm, "sponsor_changed", {"n": i}, bill=bill)
        await _event(conn, firm, "status_changed", {"n": 3}, bill=bill)
    finally:
        await conn.close()

    first = _get(endpoint_client, firm, feed, limit=2).json()
    assert [e["payload"]["n"] for e in first["events"]] == [3, 2]
    assert first["has_more"] is True
    second = _get(endpoint_client, firm, feed, limit=2, cursor=first["next_cursor"]).json()
    assert [e["payload"]["n"] for e in second["events"]] == [1, 0]
    assert second["has_more"] is False
    assert second["next_cursor"] is None

    typed = _get(endpoint_client, firm, feed, types="status_changed").json()
    assert [e["payload"]["n"] for e in typed["events"]] == [3]
    by_bill = _get(endpoint_client, firm, feed, bill_id=measure.lower()).json()
    assert len(by_bill["events"]) == 4
    future = _get(endpoint_client, firm, feed, since="2999-01-01").json()
    assert future["events"] == []
    assert future["watching"]["total"] == 1

    bad = _get(endpoint_client, firm, feed, types="not_a_type")
    assert bad.status_code == 400
