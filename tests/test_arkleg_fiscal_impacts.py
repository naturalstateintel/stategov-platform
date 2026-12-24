from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from legtrack_platform.models import (
    AlertEvent,
    Bill,
    BillFiscalImpact,
    Session,
    TenantWatchSubscription,
    TrackedBill,
)
from legtrack_platform.workers import arkleg_fiscal_impacts as fiscal
from legtrack_platform.workers.agenda_pdf_extractor import extract_text
from legtrack_platform.workers.alert_events import emit_fiscal_impact_events
from legtrack_platform.workers.notifier import _digest_item

# HB1026, 2025 regular session, as posted on the official measure page.
PAGE = fiscal.ORIGIN + "/Bills/Detail?id=HB1026&ddBienniumSession=2025%2F2025R"
PDF = (Path(__file__).parent / "fixtures" / "HB1026-DFA1.pdf").read_bytes()
HTML = """
<div><h3>DFA Fiscal Impacts</h3></div>
<div role="grid"><div role="row"><div role="gridcell">DFA1</div>
<div role="gridcell">1/12/2025</div><div role="gridcell">
<a aria-label="Download PDF" href="/Home/FTPDocument?path=%2FAssembly%2F2025%2F2025R%2FFiscal&#x2B;Impacts%2FHB1026-DFA1.pdf">PDF</a>
</div></div></div>
<section><h3>BLR Fiscal Impacts</h3><table><tr><td>March 14, 2026</td>
<td><a href="../statements/HB1026-BLR1.pdf">Download PDF</a></td></tr></table></section>
<footer><a href="/2027/session-dates.pdf">Important dates</a></footer>
"""
DFA, BLR = fiscal.discover_filings(HTML, PAGE)
BLR_PDF = (Path(__file__).parent / "fixtures" / "HB1588-FI1.pdf").read_bytes()
DFA_AGENCY = "Department of Finance and Administration"
BLR_AGENCY = "Bureau of Legislative Research"
REVENUE = "FY2026 - $29.4M General Revenue Reduction"


def test_measure_page_and_ftp_listing_agree_on_the_same_document():
    assert len(fiscal.discover_filings(HTML, PAGE)) == 2
    assert DFA.source_key == "/Assembly/2025/2025R/Fiscal Impacts/HB1026-DFA1.pdf"
    assert (
        DFA.pdf_url
        == fiscal.ORIGIN
        + "/Home/FTPDocument?path=%2FAssembly%2F2025%2F2025R%2FFiscal+Impacts%2FHB1026-DFA1.pdf"
    )
    assert (DFA.agency, DFA.posted_at) == (DFA_AGENCY, date(2025, 1, 12))
    assert BLR.pdf_url == fiscal.ORIGIN + "/statements/HB1026-BLR1.pdf"
    assert (BLR.agency, BLR.posted_at) == (BLR_AGENCY, date(2026, 3, 14))
    entries = [
        (name, {"type": "file"}) for name in ("HB1026-DFA1.pdf", "SB7-ADE1.pdf", "HB7.rtf", "x.pdf")
    ]
    listing = fiscal.ftp_filings("2025R", entries)
    assert set(listing) == {"HB1026", "SB7"}
    assert listing["HB1026"][0].source_key == DFA.source_key
    assert listing["HB1026"][0].pdf_url == DFA.pdf_url
    assert listing["SB7"][0].agency == "Department of Education"


@pytest.mark.parametrize(
    "href",
    [
        "javascript:alert(1)",
        "data:application/pdf,foo",
        "ftp://arkleg.state.ar.us/a.pdf",
        "//other.example/a.pdf",
        "https://www.arkleg.state.ar.us@other.example/a.pdf",
        "https://user@arkleg.state.ar.us/a.pdf",
        "https://arkleg.state.ar.us:8080/a.pdf",
        "/Home/FTPDocument?path=https://other.example/f.pdf",
        "/Home/FTPDocument?path=%2F%2Fother.example%2Fa.pdf",
        "/Home/FTPDocument?path=%2Fdocs%2F..%2Fa.pdf",
        "/docs/agenda.aspx",
    ],
)
def test_discovery_rejects_unsafe_or_non_pdf_links(href):
    assert fiscal.discover_filings(f'<a href="{href}">Fiscal Impact Statement</a>', PAGE) == []


def test_official_http_alias_and_duplicate_anchor_are_canonicalized():
    html = '<a href="http://www.arkleg.state.ar.us/docs/a.pdf">Fiscal Impact Statement</a>' * 2
    assert [f.pdf_url for f in fiscal.discover_filings(html, PAGE)] == [
        fiscal.ORIGIN + "/docs/a.pdf"
    ]


def test_blr_form_preserves_qualified_no_cost_comment():
    assert fiscal.extract_fields(extract_text(BLR_PDF), fiscal.Filing("key", BLR.pdf_url)) == (
        BLR_AGENCY,
        date(2025, 3, 11),
        "No additional costs to the agency.",
    )


def test_real_dfa_pdf_distinguishes_cost_from_tax_threshold_and_effective_date():
    body = extract_text(PDF)
    assert "$90,000" in body
    assert fiscal.extract_fields(body, DFA) == (DFA_AGENCY, date(2025, 1, 12), REVENUE)
    archive = fiscal.Filing(DFA.source_key, DFA.pdf_url)
    assert fiscal.extract_fields(body, archive) == (DFA_AGENCY, date(2025, 1, 10), REVENUE)


@pytest.mark.parametrize(
    ("agency", "reported", "expected"),
    [
        (BLR_AGENCY, "This bill will have no fiscal impact.", "No fiscal impact"),
        (BLR_AGENCY, "$1.4M/yr General Revenue", "$1.4M/yr General Revenue"),
        ("Department of Education", "$250,000 one-time", "$250,000 one-time"),
        (DFA_AGENCY, "The fiscal impact cannot be determined at this time.", "Undetermined"),
        (
            DFA_AGENCY,
            "No fiscal impact to counties; state costs increase by $120,000.",
            "No fiscal impact to counties; state costs increase by $120,000.",
        ),
    ],
)
def test_extract_reported_amounts_and_qualifications(agency, reported, expected):
    document = f"""{agency}
Fiscal Impact Statement
Date Issued: March 14, 2026
Basic Change: A tax credit of $500 will take effect on January 1, 2027.
Fiscal Impact:
{reported}

Resources Required: The program budget is $500,000.
"""
    assert fiscal.extract_fields(document, fiscal.Filing("key", BLR.pdf_url)) == (
        agency,
        date(2026, 3, 14),
        expected,
    )


def test_unreported_impact_and_length_limit():
    empty = fiscal.Filing("key", BLR.pdf_url)
    assert fiscal.extract_fields("Effective date: March 1, 2027. Tax credit: $200.", empty) == (
        None,
        None,
        None,
    )
    line = (
        "$1 million in additional general revenue " + "subject to legislative appropriations " * 6
    )
    summary = fiscal.extract_fields("Fiscal Impact: " + line, empty)[2]
    assert len(summary) <= 160 and summary.endswith("…")
    assert line.startswith(summary.removesuffix("…"))


async def test_ingest_api_alerts_and_revisions(db, endpoint_client, test_user, monkeypatch):
    session = Session(code=uuid4().hex, year=2025, name="Fiscal test", session_type="regular")
    db.add(session)
    await db.flush()
    session_id = session.id
    bill, other = [
        Bill(session_id=session.id, bill_id=f"HB{n}", bill_type="HB", chamber="H", bill_number=n)
        for n in (1026, 1027)
    ]
    db.add_all([bill, other])
    await db.flush()
    sub = TenantWatchSubscription(
        id=uuid4(), tenant_key=str(uuid4()), item_type="bill", jurisdiction="AR", bill_id=bill.id
    )
    future = TenantWatchSubscription(
        id=uuid4(),
        tenant_key=str(uuid4()),
        item_type="bill",
        jurisdiction="AR",
        bill_id=bill.id,
        created_at=datetime.now(UTC) + timedelta(days=1),
    )
    db.add_all([sub, future, TrackedBill(user_id=test_user.id, bill_id=bill.id)])
    await db.commit()

    @asynccontextmanager
    async def scope():
        yield db
        await db.commit()

    monkeypatch.setattr(fiscal, "session_scope", scope)
    routes = {
        PAGE: httpx.Response(200, text=HTML),
        DFA.pdf_url: httpx.Response(200, content=PDF),
        BLR.pdf_url: httpx.Response(503),
    }

    async def events():
        return (
            await db.scalars(
                select(AlertEvent).where(AlertEvent.bill_id == bill.id).order_by(AlertEvent.seq)
            )
        ).all()

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: routes[str(req.url)])
        ) as client:

            async def poll():
                return await fiscal.ingest_bill(
                    client, "HB1026", "2025R", bill.id, [fiscal.Filing(DFA.source_key, DFA.pdf_url)]
                )

            assert await poll() == 1  # BLR unavailable; the DFA filing still lands
            initial = await db.scalar(
                select(BillFiscalImpact).where(BillFiscalImpact.bill_id == bill.id)
            )
            initial_stamp = initial.updated_at
            statement_id = str(initial.id)
            assert initial.content_hash == hashlib.sha256(PDF).hexdigest()
            assert initial.extracted_text and "$90,000" in initial.extracted_text
            assert await poll() == 0
            await db.refresh(initial)
            assert initial.updated_at == initial_stamp
            assert await emit_fiscal_impact_events(db) == 0
            emitted = await events()
            assert len(emitted) == 2
            assert {(e.user_id, e.subscription_item_id) for e in emitted} == {
                (test_user.id, None),
                (None, sub.id),
            }
            assert {e.event_type for e in emitted} == {"fiscal_impact_posted"}
            expected = dict(
                title=fiscal.TITLE,
                agency=DFA_AGENCY,
                posted_at="2025-01-12",
                cost_summary=REVENUE,
                pdf_url=DFA.pdf_url,
            )
            assert emitted[0].payload == dict(
                expected, fiscal_impact_id=statement_id, content_hash=initial.content_hash
            )

            # A PDF library upgrade can read the same file differently. The text
            # refreshes, but someone who started watching later gets no alert.
            late = TenantWatchSubscription(
                id=uuid4(),
                tenant_key=str(uuid4()),
                item_type="bill",
                jurisdiction="AR",
                bill_id=bill.id,
                created_at=datetime.now(UTC),
            )
            db.add(late)
            await db.commit()
            with monkeypatch.context() as patch:
                patch.setattr(fiscal, "extract_text", lambda pdf: extract_text(pdf) + "\nreread")
                assert await poll() == 1
            await db.refresh(initial)
            assert initial.extracted_text.endswith("reread")
            assert initial.updated_at == initial_stamp
            assert await emit_fiscal_impact_events(db) == 0
            assert len(await events()) == 2
            await db.delete(late)
            await db.commit()

            # ArkLeg can replace PDF bytes at the same URL without changing the estimate.
            routes[DFA.pdf_url] = httpx.Response(200, content=PDF + b"\n% corrected filing\n")
            assert await poll() == 1
            await db.refresh(initial)
            assert str(initial.id) == statement_id and initial.updated_at > initial_stamp
            assert len(await events()) == 4
            assert (await events())[-1].payload["content_hash"] == initial.content_hash

            routes[BLR.pdf_url] = httpx.Response(200, content=BLR_PDF)
            assert await poll() == 1
            assert await poll() == 0
            emitted = await events()
            assert len(emitted) == 6
            second_id = emitted[-1].payload["fiscal_impact_id"]
            assert UUID(second_id) != initial.id
            assert emitted[-1].payload["agency"] == BLR_AGENCY
            routes[PAGE] = httpx.Response(503)
            assert await poll() == 0  # FTP fallback with the same bytes
            assert len(await events()) == 6

        expected_items = [
            dict(
                expected,
                id=second_id,
                cost_summary="No additional costs to the agency.",
                agency=BLR_AGENCY,
                posted_at="2026-03-14",
                pdf_url=BLR.pdf_url,
            ),
            dict(expected, id=statement_id),
        ]
        for path in (f"/api/bills/{bill.id}", f"/api/bills/{bill.id}/versions"):
            response = endpoint_client.get(path)
            assert (
                response.status_code == 200 and response.json()["fiscal_impacts"] == expected_items
            )
        assert endpoint_client.get(f"/api/bills/{other.id}").json()["fiscal_impacts"] == []
        listing = endpoint_client.get(
            "/api/bills", params={"session_code": session.code, "sort": "bill_id"}
        ).json()
        assert [b["fiscal_impacts"] for b in listing["bills"]] == [expected_items, []]
    finally:
        await db.rollback()
        await db.execute(delete(Session).where(Session.id == session_id))
        await db.commit()


def test_email_digest_keeps_separate_statements_and_links_to_source():
    row = SimpleNamespace(
        bill_number="HB1026",
        session_code="2025R",
        chamber="H",
        event_type="fiscal_impact_posted",
        payload=dict(
            fiscal_impact_id="a",
            content_hash="v1",
            agency=DFA_AGENCY,
            cost_summary=REVENUE,
            pdf_url=DFA.pdf_url,
        ),
    )
    item = _digest_item(row)
    assert item["links"][0] == ("Read the fiscal impact statement", DFA.pdf_url)
    assert item["group"] == "Documents"
    assert REVENUE in item["headline"] and DFA_AGENCY in item["headline"]
    for key, value in (("fiscal_impact_id", "b"), ("content_hash", "v2")):
        row.payload[key] = value
        assert _digest_item(row)["dedupe_key"] != item["dedupe_key"]


async def test_full_pass_prioritizes_ftp_revisions_and_rotates_measure_pages(db, monkeypatch):
    from contextlib import nullcontext

    # Multiple states can have the same session code and measure number.
    year = 2700 + uuid4().int % 7000
    code = f"{year}R"
    for jurisdiction in ("AR", "MS"):
        session = Session(
            code=code, jurisdiction=jurisdiction, year=year, session_type="regular", name="Probe"
        )
        db.add(session)
        await db.flush()
        measures = ["HB1001", "HB1002", "HB1003"] if jurisdiction == "AR" else ["SB9"]
        db.add_all(
            [
                Bill(
                    session_id=session.id,
                    bill_id=m,
                    bill_type=m[:2],
                    chamber=m[0],
                    bill_number=int(m[2:]),
                )
                for m in measures
            ]
        )
    await db.flush()

    @asynccontextmanager
    async def scope():
        yield db

    def directory(_ftp, path):
        assert path == f"/Assembly/{fiscal.biennium_session(code)}/Fiscal Impacts"
        return [("HB1003-DFA1.pdf", {"type": "file", "modify": "20250112120000"})]

    checked = []

    async def ingest(_client, measure, session_code, _bid, filings):
        checked.append((measure, session_code, len(filings)))
        return 0

    monkeypatch.setattr(fiscal, "session_scope", scope)
    monkeypatch.setattr(fiscal.arkleg_ftp, "mlsd", directory)
    monkeypatch.setattr(fiscal, "_BATCH", 2)
    monkeypatch.setattr(fiscal, "_last_checked", {})
    monkeypatch.setattr(fiscal, "ingest_bill", ingest)
    await fiscal.run_pass(code, nullcontext)
    assert checked == [("HB1003", code, 1), ("HB1001", code, 0)]
    await fiscal.run_pass(code, nullcontext)
    assert checked[2][0] == "HB1002"
    assert all(measure != "SB9" for measure, _, _ in checked)
