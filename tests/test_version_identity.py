"""Recorded HB1001 correction plus adversarial identity and downstream gates."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete, literal, select

from legtrack_platform.ai import bill_summary
from legtrack_platform.models import (
    Bill,
    BillSummary,
    BillVersion,
    BillVersionText,
    BillVersionTextRevision,
    Session,
)
from legtrack_platform.workers import version_identity as vi
from legtrack_platform.workers import version_text_ingester as vti

FIXTURES = Path(__file__).parent / "fixtures" / "version_identity"
MUTABLE = (
    "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1001.pdf"
)
ORIGINAL = "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1001%2FHB1001_011320251439.pdf"
ORIGINAL_SHA = "4b6b2bd263bbed40239defd58a2eb73b938e90b3601053f8e313159b3173f6fd"
V2_SHA = "0437c6e69271f6d710b908e8ad8a53900564adbbe2898de9c4a23739e5949681"


@pytest.mark.parametrize("code", ["Rd65", "TEST2025R", "", "25R", "2026S", "2025R?"])
def test_malformed_session_has_no_biennium(code):
    assert vi.biennium_session(code) is None


def test_recorded_original_is_not_current_v2():
    assert (
        hashlib.sha256((FIXTURES / "hb1001-original.pdf").read_bytes()).hexdigest() == ORIGINAL_SHA
    )
    assert hashlib.sha256((FIXTURES / "hb1001-current-v2.pdf").read_bytes()).hexdigest() == V2_SHA
    assert (
        vi.original_archive_url((FIXTURES / "hb1001-previous.html").read_text(), "HB1001", "2025R")
        == ORIGINAL
    )
    assert vi.mutable_arkleg_url(MUTABLE)
    assert not vi.mutable_arkleg_url(ORIGINAL)


@pytest.mark.parametrize(
    "old,new",
    [
        ("HB1001 Previous Versions", "HB1002 Previous Versions"),
        ("HB1001 Original", "HB1001 V1"),
        (
            "%2FBills%2F2025R%2FPublic%2FHB1001%2FHB1001_011320251439.pdf",
            "%2FBills%2F2026F%2FPublic%2FHB1001%2FHB1001_011320251439.pdf",
        ),
        (
            "%2FBills%2F2025R%2FPublic%2FHB1001%2FHB1001_011320251439.pdf",
            "%2FBills%2F2025R%2FPublic%2FHB1001.pdf",
        ),
        ('href="/Home/FTPDocument', 'href="https://evil.example/Home/FTPDocument'),
        ('href="/Home/FTPDocument', 'href="https://www.arkleg.state.ar.us:bad/Home/FTPDocument'),
        ('href="/Home/FTPDocument', 'href="https://[invalid/Home/FTPDocument'),
        ("HB1001_011320251439.pdf", "..%2FHB1001_011320251439.pdf"),
    ],
)
def test_original_resolution_rejects_wrong_identity_and_unsafe_links(old, new):
    page = (FIXTURES / "hb1001-previous.html").read_text().replace(old, new)
    assert vi.original_archive_url(page, "HB1001", "2025R") is None


def test_ambiguous_original_is_unavailable_and_dates_are_not_inferred():
    page = (FIXTURES / "hb1001-previous.html").read_text()
    page += '<a href="/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1001%2FHB1001_999.pdf">HB1001 Original</a>'
    assert vi.original_archive_url(page, "HB1001", "2025R") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        MUTABLE,
        MUTABLE.replace(".pdf", "%2Epdf"),
        MUTABLE + "&download=1#section",
        MUTABLE.replace("?path=", "?download=1&path="),
        MUTABLE.replace("Bills", "%42ills"),
        MUTABLE.replace("%2F", "%252F"),
        ORIGINAL,
        "https://www.arkleg.state.ar.us/Acts/FTPDocument?path=%2FACT1.pdf",
        "https://example.org/HB1001.pdf",
        None,
    ],
)
async def test_python_and_sql_identity_policy_agree(db, url):
    sql = await db.scalar(select(vi._mutable_sql(literal(url))))
    assert sql is vi.mutable_arkleg_url(url)


@pytest.mark.asyncio
async def test_worker_uses_recorded_original_and_retains_provenance(monkeypatch):
    requested = []

    def handler(request):
        requested.append(str(request.url))
        if request.url.path == "/Bills/PreviousVersions":
            return httpx.Response(200, content=(FIXTURES / "hb1001-previous.html").read_bytes())
        assert str(request.url) == ORIGINAL
        return httpx.Response(200, content=(FIXTURES / "hb1001-original.pdf").read_bytes())

    async def store(key, content):
        assert key.endswith(ORIGINAL_SHA + ".pdf")
        return key

    monkeypatch.setattr(vti.storage, "put_bytes", store)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        row = await vti._fetch_and_extract(
            client, uuid.uuid4(), 123, MUTABLE, "Draft", "HB1001", "2025R"
        )
    assert row["extract_status"] == "ok"
    assert row["pdf_sha256"] == ORIGINAL_SHA
    assert row["source_url"] == ORIGINAL
    assert row["source_resolution"]["published_at"] is None
    assert row["source_resolution"]["metadata_url"] == MUTABLE
    assert row["source_resolution"]["listing_sha256"]
    assert MUTABLE not in requested
    assert vi.version_identity_verified(MUTABLE, "Draft", ORIGINAL, row["source_resolution"])
    assert not vi.version_identity_verified(
        MUTABLE, "Engrossed", ORIGINAL, row["source_resolution"]
    )


@pytest.mark.asyncio
async def test_ambiguous_stage_never_downloads_current_text():
    def handler(request):
        pytest.fail("An Engrossed label cannot select V2 or current text")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        row = await vti._fetch_and_extract(
            client, uuid.uuid4(), 1, MUTABLE, "Engrossed", "HB1001", "2025R"
        )
    assert row["extract_status"] == "error"
    assert row["source_resolution"]["status"] == "unresolved"


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect_listing", [True, False])
async def test_resolved_source_redirect_cannot_swap_the_document(monkeypatch, redirect_listing):
    def handler(request):
        if request.url.host == "evil.example":
            return httpx.Response(200, content=(FIXTURES / "hb1001-previous.html").read_bytes())
        if request.url.path == "/Bills/PreviousVersions":
            if redirect_listing:
                return httpx.Response(
                    302, headers={"location": "https://evil.example/Bills/PreviousVersions"}
                )
            return httpx.Response(200, content=(FIXTURES / "hb1001-previous.html").read_bytes())
        if str(request.url) == ORIGINAL:
            return httpx.Response(302, headers={"location": MUTABLE})
        assert str(request.url) == MUTABLE
        return httpx.Response(200, content=(FIXTURES / "hb1001-current-v2.pdf").read_bytes())

    async def forbidden_store(*args):
        pytest.fail("An unverified redirect must never be archived as the named version")

    monkeypatch.setattr(vti.storage, "put_bytes", forbidden_store)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        row = await vti._fetch_and_extract(
            client, uuid.uuid4(), 1, MUTABLE, "Draft", "HB1001", "2025R"
        )
    assert row["extract_status"] == "error"
    assert row["pdf_sha256"] is None and row["text_content"] == ""


@pytest.mark.asyncio
async def test_legacy_repair_preserves_history_and_gates_every_consumer(
    db, endpoint_client, monkeypatch
):
    """Exercise real polling, API reads and summary selection against the saved source."""
    # extract_pending_versions opens its own session_scope(); point it at the
    # test database instead of whatever DATABASE_URL the settings default to.
    from sqlalchemy.ext.asyncio import async_sessionmaker

    import legtrack_platform.db as dbmod

    monkeypatch.setattr(
        dbmod, "_sessionmaker", async_sessionmaker(db.bind, expire_on_commit=False)
    )
    session = Session(
        code="2025R",
        year=2025,
        session_type="regular",
        name="Recorded audit sample",
        jurisdiction="AR",
    )
    # This dedicated test database has no production data. Reuse a session
    # seeded by another test but own/delete only the bill created here.
    existing = (
        await db.execute(
            select(Session).where(Session.code == "2025R", Session.jurisdiction == "AR")
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(session)
        await db.flush()
    else:
        session = existing
    # Other tests seed HB1001 into the shared 2025R session and leave it there
    # (uq_bills_session_billid), and the saved ArkLeg listing is HB1001's, so
    # reuse that row when it exists and clean up only what this test adds.
    bill = (
        await db.execute(
            select(Bill).where(Bill.session_id == session.id, Bill.bill_id == "HB1001")
        )
    ).scalar_one_or_none()
    owns_bill = bill is None
    if owns_bill:
        bill = Bill(
            session_id=session.id,
            bill_id="HB1001",
            chamber="H",
            bill_type="HB",
            bill_number=1001,
            title="Recorded audit fixture",
        )
        db.add(bill)
        await db.flush()
    doc_id = int(uuid.uuid4().hex[:12], 16)
    version = BillVersion(bill_id=bill.id, doc_id=doc_id, version_label="Draft", pdf_url=MUTABLE)
    db.add(version)
    await db.flush()
    old_text = vti.extract_text((FIXTURES / "hb1001-current-v2.pdf").read_bytes())
    old = BillVersionText(
        bill_version_id=version.id,
        source_url=MUTABLE,
        pdf_sha256=V2_SHA,
        text_content=old_text,
        char_count=len(old_text),
        extract_status="ok",
        extractor="pypdf",
        object_key="bill-versions/legacy.pdf",
        updated_at=datetime.now(UTC) - timedelta(days=1),
    )
    summary = BillSummary(
        bill_id=bill.id,
        bill_version_id=version.id,
        status="ok",
        source_sha256=bill_summary.text_sha(old_text),
        sentences=[{"text": "Old derived statement", "cites": ["s1"]}],
        citations=[{"id": "s1", "kind": "bill_text", "url": MUTABLE}],
        model="fixture",
        prompt_version="fixture",
        cost_usd=0,
    )
    db.add_all([old, summary])
    await db.commit()
    bill_uuid, session_uuid, version_uuid = bill.id, session.id, version.id
    try:
        response = endpoint_client.get(f"/api/bills/{bill.id}/versions").json()["versions"][0]
        assert response["has_text"] is False
        assert response["version_identity"] == "unverified"
        assert response["pdf_url"] is None
        assert response["metadata_pdf_url"] == MUTABLE
        assert endpoint_client.get(f"/api/bills/{bill.id}").json()["versions"][0]["pdf_url"] is None
        assert (
            endpoint_client.get(f"/api/bills/{bill.id}/versions/{doc_id}/text").status_code == 404
        )
        diff = endpoint_client.get(
            f"/api/bills/{bill.id}/diff?from_doc={doc_id}&to_doc={doc_id}"
        ).json()
        assert diff["available"] is False and diff["reason"] == "version_identity_unverified"
        assert await bill_summary.summary_for_bill(db, bill) is None
        assert version.id not in [r[1] for r in await bill_summary.work_list(db, 100)]
        assert version.id in [r[0] for r in await vti._select_pending(db, 100)]
        await db.commit()

        def handler(request):
            if request.url.path == "/Bills/PreviousVersions":
                return httpx.Response(200, content=(FIXTURES / "hb1001-previous.html").read_bytes())
            assert str(request.url) == ORIGINAL
            return httpx.Response(200, content=(FIXTURES / "hb1001-original.pdf").read_bytes())

        async def store(key, content):
            return key

        monkeypatch.setattr(vti.storage, "put_bytes", store)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            stats = await vti.extract_pending_versions(client, limit=100)
        assert stats["ok"] >= 1
        await db.refresh(old)
        assert old.pdf_sha256 == ORIGINAL_SHA and old.source_url == ORIGINAL
        prior = (
            (
                await db.execute(
                    select(BillVersionTextRevision).where(
                        BillVersionTextRevision.bill_version_id == version.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(prior) == 1
        assert prior[0].previous["pdf_sha256"] == V2_SHA
        assert prior[0].previous["text_content"] == old_text
        assert prior[0].previous["source_url"] == MUTABLE
        response = endpoint_client.get(f"/api/bills/{bill.id}/versions").json()["versions"][0]
        assert response["has_text"] is True and response["pdf_url"] == ORIGINAL
        assert response["version_identity"] == "resolved"
        assert endpoint_client.get(f"/api/bills/{bill.id}").json()["versions"][0]["pdf_url"] == ORIGINAL
        assert (
            endpoint_client.get(f"/api/bills/{bill.id}/versions/{doc_id}/text").status_code == 200
        )
        # Corrected bytes invalidate the old derived summary immediately.
        assert await bill_summary.summary_for_bill(db, bill) is None
        assert version.id in [r[1] for r in await bill_summary.work_list(db, 100)]
        assert version.id not in [r[0] for r in await vti._select_pending(db, 100)]

        # An identical repeat preserves byte identity without manufacturing
        # another correction event or replacing the archive object.
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            repeated = await vti._fetch_and_extract(
                client, version.id, doc_id, MUTABLE, "Draft", "HB1001", "2025R"
            )
        await vti._upsert_texts(db, [repeated])
        await db.flush()
        assert (
            len(
                (
                    await db.execute(
                        select(BillVersionTextRevision).where(
                            BillVersionTextRevision.bill_version_id == version.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            == 1
        )

        failed = {"bill_version_id": version.id, "extract_status": "error"}
        await vti._upsert_texts(db, [failed])
        await db.flush()
        await db.refresh(old)
        assert old.pdf_sha256 == ORIGINAL_SHA and old.source_url == ORIGINAL
        assert old.extract_status == "ok"
    finally:
        await db.rollback()
        if owns_bill:
            await db.execute(delete(Bill).where(Bill.id == bill_uuid))
        else:
            await db.execute(delete(BillSummary).where(BillSummary.bill_version_id == version_uuid))
            await db.execute(delete(BillVersion).where(BillVersion.id == version_uuid))
        if existing is None:
            await db.execute(delete(Session).where(Session.id == session_uuid))
        await db.commit()


SB4_PUBLIC = "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2027R%2FPublic%2FSB4.pdf"


def test_empty_listing_is_bill_scoped_and_lists_nothing():
    page = (FIXTURES / "sb4-2027r-previous.html").read_text()
    assert vi.no_previous_versions(page, "SB4", "2027R")
    assert vi.original_archive_url(page, "SB4", "2027R") is None
    assert not vi.no_previous_versions(page, "SB5", "2027R")
    assert not vi.no_previous_versions(
        (FIXTURES / "hb1001-previous.html").read_text(), "HB1001", "2025R"
    )
    listed = page.replace(
        "No previous versions found for SB4.</div>",
        'No previous versions found for SB4.</div><a href="/Home/FTPDocument?path=%2FBills%2F2027R%2FPublic%2FSB4%2FSB4_1.pdf">x</a>',
    )
    assert not vi.no_previous_versions(listed, "SB4", "2027R")


def _sb4_handler(listings, requested):
    def handler(request):
        requested.append(request.url.path)
        if request.url.path == "/Bills/PreviousVersions":
            return httpx.Response(200, content=listings.pop(0))
        assert str(request.url) == SB4_PUBLIC
        return httpx.Response(200, content=(FIXTURES / "hb1001-original.pdf").read_bytes())

    return handler


@pytest.mark.asyncio
async def test_never_amended_draft_uses_the_public_text(monkeypatch):
    empty = (FIXTURES / "sb4-2027r-previous.html").read_bytes()
    requested = []

    async def store(key, content):
        return key

    monkeypatch.setattr(vti.storage, "put_bytes", store)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_sb4_handler([empty, empty], requested))) as client:
        row = await vti._fetch_and_extract(client, uuid.uuid4(), 9, SB4_PUBLIC, "Draft", "SB4", "2027R")
    assert requested == ["/Bills/PreviousVersions", "/Home/FTPDocument", "/Bills/PreviousVersions"]
    assert row["extract_status"] == "ok"
    assert row["source_url"] == SB4_PUBLIC
    assert row["source_resolution"]["status"] == "single_version"
    assert vi.version_identity_verified(SB4_PUBLIC, "Draft", SB4_PUBLIC, row["source_resolution"])
    assert not vi.version_identity_verified(SB4_PUBLIC, "Engrossed", SB4_PUBLIC, row["source_resolution"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        MUTABLE,
        SB4_PUBLIC.replace("SB4.pdf", "SB40.pdf"),
        SB4_PUBLIC.replace("2027R", "2025R"),
        SB4_PUBLIC + "&download=1",
        SB4_PUBLIC + "&x=",
        SB4_PUBLIC.replace("?path=", "?path=&path="),
    ],
)
async def test_empty_listing_never_vouches_for_another_bills_pdf(url):
    empty = (FIXTURES / "sb4-2027r-previous.html").read_bytes()

    def handler(request):
        if request.url.path == "/Bills/PreviousVersions":
            return httpx.Response(200, content=empty)
        pytest.fail("Only SB4's own public PDF may be read on SB4's empty listing")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        row = await vti._fetch_and_extract(client, uuid.uuid4(), 9, url, "Draft", "SB4", "2027R")
    assert row["extract_status"] == "error"
    assert row["source_resolution"] is None or row["source_resolution"]["status"] == "unresolved"


def test_single_version_links_are_never_shown():
    assert vi.public_pdf_url(SB4_PUBLIC, "SB4", "2027R")
    assert vi.public_pdf_url("https://arkleg.state.ar.us/Bills/2027R/Public/SB4.pdf", "SB4", "2027R")
    assert vi.stable_link(SB4_PUBLIC) is None
    assert vi.stable_link(ORIGINAL) == ORIGINAL


@pytest.mark.asyncio
async def test_amendment_during_download_leaves_the_text_unresolved(monkeypatch):
    empty = (FIXTURES / "sb4-2027r-previous.html").read_bytes()
    amended = empty.replace(
        b"No previous versions found for SB4.</div>",
        b'</div><a href="/Home/FTPDocument?path=%2FBills%2F2027R%2FPublic%2FSB4%2FSB4_111720261000.pdf">SB4 Original</a>',
    )

    async def forbidden_store(*args):
        pytest.fail("Bytes fetched across an amendment must not be archived")

    monkeypatch.setattr(vti.storage, "put_bytes", forbidden_store)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_sb4_handler([empty, amended], []))) as client:
        row = await vti._fetch_and_extract(client, uuid.uuid4(), 9, SB4_PUBLIC, "Draft", "SB4", "2027R")
    assert row["extract_status"] == "error"
    assert row["source_resolution"]["status"] == "unresolved"


@pytest.mark.asyncio
async def test_python_and_sql_accept_the_same_single_version(db):
    proof = {"status": "single_version", "metadata_url": SB4_PUBLIC, "metadata_label": "Draft", "resolved_url": SB4_PUBLIC}
    sid = uuid.uuid4()
    # Never committed; a private code keeps clear of sessions other tests seed.
    db.add(Session(id=sid, jurisdiction="AR", code=uuid.uuid4().hex[:12], year=2027, session_type="regular", name="t"))
    bill = Bill(id=uuid.uuid4(), session_id=sid, bill_id="SB4", chamber="S", bill_type="B", bill_number=4, title="t")
    db.add(bill)
    v = BillVersion(id=uuid.uuid4(), bill_id=bill.id, version_label="Draft", pdf_url=SB4_PUBLIC)
    db.add(v)
    await db.flush()
    for label, src, expect in [("Draft", SB4_PUBLIC, True), ("Engrossed", SB4_PUBLIC, False), ("Draft", MUTABLE, False)]:
        v.version_label = label
        t = BillVersionText(bill_version_id=v.id, source_url=src, extract_status="ok", text_content="x", char_count=1, source_resolution=proof | {"resolved_url": src})
        db.add(t)
        await db.flush()
        sql = await db.scalar(
            select(vi.trusted_version_text_sql()).select_from(BillVersion).join(BillVersionText, BillVersionText.bill_version_id == BillVersion.id).where(BillVersion.id == v.id)
        )
        assert sql is expect is vi.version_identity_verified(SB4_PUBLIC, label, src, t.source_resolution)
        await db.delete(t)
        await db.flush()
