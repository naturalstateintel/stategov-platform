"""Arkansas Code indexing from source text through the public read endpoints."""

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from legtrack_platform import citation_index
from legtrack_platform.api import global_search
from legtrack_platform.code_citations import parse_code_citations, parse_code_query
from legtrack_platform.models import Bill, BillCodeCitation, BillVersion, BillVersionText, Session
from legtrack_platform.workers.version_text_ingester import _upsert_texts


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Arkansas Code § 6-17-2403(a)(1), concerning salaries, is amended to read as follows:",
            [("6-17-2403", "amends")],
        ),
        (
            "Arkansas Code §§ 26-51-201, 26-51-202(a), and 26-51-205 are repealed.",
            [("26-51-201", "repeals"), ("26-51-202", "repeals"), ("26-51-205", "repeals")],
        ),
        (
            "SECTION 1. Arkansas Code § 6-17-2403, concerning § 6-17-201, is 36\n"
            "As Engrossed: H3/19/25 SB320\n03-19-2025 11:10:00 ABC012\nrepealed.",
            [("6-17-201", "references"), ("6-17-2403", "repeals")],
        ),
        (
            "Arkansas Code Title 26, Chapter 51, Subchapter 2, is amended to add an additional section.",
            [("Title 26, Chapter 51", "adds")],
        ),
        ("Arkansas Code Title 26, Chapter 51", [("Title 26, Chapter 51", "references")]),
        (
            "SECTION 1. Arkansas Code §§ 6-17-201 and Arkansas Code § 6-17-202 are repealed.",
            [("6-17-201", "repeals"), ("6-17-202", "repeals")],
        ),
        (
            "Arkansas Code § 19-4-518(a)(1) and (2) are amended.",
            [("19-4-518", "amends")],
        ),
        (
            "Arkansas Code § 6-17-203, concerning eligibility under § 6-17-202, is amended.",
            [("6-17-202", "references"), ("6-17-203", "amends")],
        ),
        ("The agency must not repeal ACA § 1-2-113.", [("1-2-113", "references")]),
        ("To enact A.C.A. § 26-51-201.", [("26-51-201", "enacts")]),
        ("This Act adds ACA § 14-54-103.", [("14-54-103", "adds")]),
        (
            "Arkansas Code Annotated Section 4 - 2A - 103.1(c) is amended.",
            [("4-2A-103.1", "amends")],
        ),
        (
            "See § 26-51-201. ACA § 6-17-1001 is enacted. ACA § 6-17-201 is added. "
            "A.C.A. § 26-51-201 is amended. See § 26-51-201 again.",
            [("6-17-201", "adds"), ("6-17-1001", "enacts"), ("26-51-201", "amends")],
        ),
        (
            "Arkansas Code §§ 26-51-201 through 26-51-205 are repealed.",
            [("26-51-201", "repeals"), ("26-51-205", "repeals")],
        ),
        (
            "SECTION 1. Arkansas Code § 6-17-201 is amended to read as follows: "
            "If § 6-17-203 is repealed, the deadline moves. "
            "SECTION 2. DO NOT CODIFY. See § 14-54-103.",
            [("6-17-201", "amends"), ("6-17-203", "references")],
        ),
        (
            "HB1001, SB 12. Filed 2025-01-15 or 03-19-2025. Call 501-555-0100. "
            "Arkansas Code 12-11-2025. Budget $26-51-201. Page 26-51-201. Lines 6-17. See § 2025-01-15, "
            "§ 501-555-0100, § 29-51-201, § 26-51-20100, § 26-51-201X.",
            [],
        ),
    ],
)
def test_parse_code_citations(text, expected):
    assert [(r.citation, r.action_verb) for r in parse_code_citations(text)] == expected


@pytest.mark.parametrize(
    ("query", "canonical"),
    [
        ("26-51-201", "26-51-201"),
        ("§ 26-51-201(a)", "26-51-201"),
        ("26-51", "Title 26, Chapter 51"),
        ("title 26, chapter 51", "Title 26, Chapter 51"),
        ("2025-01-15", None),
        ("26-51-201 or HB1001", None),
    ],
)
def test_parse_code_query(query, canonical):
    location = parse_code_query(query)
    assert (location.citation if location else None) == canonical


async def seed_versions(db, jurisdiction="AR"):
    session = Session(
        code=f"W58D-{uuid4().hex[:8]}",
        jurisdiction=jurisdiction,
        year=2025,
        session_type="regular",
        name="Citation test session",
    )
    bill = Bill(
        session=session,
        bill_id="HB1001",
        chamber="H",
        bill_type="B",
        bill_number=1001,
        title="An act concerning filing requirements",
    )
    versions = [
        BillVersion(bill=bill, version_label="Filed", filed_date=date(2025, 1, 15)),
        BillVersion(bill=bill, version_label="Enrolled", filed_date=date(2025, 3, 15)),
    ]
    db.add_all(versions)
    await db.flush()
    return session, bill, versions


def extracted(version, text, status="ok"):
    return {
        "bill_version_id": version.id,
        "text_content": text,
        "char_count": len(text),
        "extract_status": status,
        "retrieved_at": datetime.now(UTC),
        "source_url": "https://example.org/filed.pdf",
        "extractor": "pypdf",
        "pdf_sha256": None,
        "object_key": None,
        "source_resolution": None,
    }


async def indexed(db, versions):
    return (
        await db.execute(
            select(BillCodeCitation.id, BillCodeCitation.citation, BillCodeCitation.action_verb)
            .where(BillCodeCitation.bill_version_id.in_([v.id for v in versions]))
            .order_by(BillCodeCitation.citation)
        )
    ).all()


async def test_ingest_replaces_only_accepted_version_and_rolls_back_atomically(db):
    _, _, versions = await seed_versions(db)
    a, b = versions
    initial = [
        extracted(a, "Arkansas Code § 6-17-201 is amended."),
        extracted(b, "ACA § 26-51-201 is repealed."),
    ]
    await _upsert_texts(db, initial)
    first = await indexed(db, versions)
    await _upsert_texts(db, initial)
    await _upsert_texts(db, [extracted(a, "", "error")])
    assert await indexed(db, versions) == first
    txn = await db.begin_nested()
    await _upsert_texts(db, [extracted(a, "ACA § 6-17-202 is enacted.")])
    rows = await indexed(db, versions)
    assert [(r.citation, r.action_verb) for r in rows] == [
        ("26-51-201", "repeals"),
        ("6-17-202", "enacts"),
    ]
    await txn.rollback()
    assert await indexed(db, versions) == first
    await _upsert_texts(db, [extracted(a, "No statutory reference.")])
    assert await indexed(db, versions) == await indexed(db, [b])


async def test_backfill_legacy_text_is_idempotent_with_empty_and_untrusted_versions(
    db, monkeypatch
):
    _, bill, versions = await seed_versions(db)
    _, _, foreign = await seed_versions(db, "MS")
    for version in versions + foreign:
        db.add(BillVersionText(bill_version_id=version.id, text_content="See § 26-51-201."))
    empty = BillVersion(bill=bill, version_label="Reprint")
    db.add(empty)
    await db.flush()
    db.add(BillVersionText(bill_version_id=empty.id, extract_status="empty", text_content=""))
    versions.append(empty)
    versions[1].pdf_url = "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB1001.pdf"
    await db.flush()

    @asynccontextmanager
    async def scope():
        yield db

    monkeypatch.setattr(citation_index, "session_scope", scope)
    assert await citation_index.backfill_code_citations(batch_size=1) >= 3
    first = await indexed(db, versions + foreign)
    assert len(first) == 1 and first == await indexed(db, versions[:1])
    assert first[0].citation == "26-51-201"
    await citation_index.backfill_code_citations(batch_size=2)
    assert await indexed(db, versions + foreign) == first


async def test_detail_list_and_global_search_share_index(endpoint_client, db, monkeypatch):
    session, bill, (old, new) = await seed_versions(db)
    other = Bill(session=session, bill_id="HB1002", chamber="H", bill_type="B", bill_number=1002)
    near = BillVersion(bill=other, version_label="Filed")
    db.add(near)
    await db.flush()
    await _upsert_texts(
        db,
        [
            extracted(old, "Arkansas Code § 26-51-201 is amended."),
            extracted(
                new,
                "See § 26-51-201 and 26-51-202. Arkansas Code Title 26, Chapter 51, "
                "Subchapter 2, is amended to add an additional section.",
            ),
            extracted(near, "Arkansas Code § 26-510-201 is repealed."),
        ],
    )
    await db.commit()

    async def offline(*args):
        return None, "offline"

    monkeypatch.setattr(global_search, "_embed_or_reason", offline)
    client = endpoint_client
    try:
        detail = client.get(f"/api/bills/{bill.id}").json()
        assert detail["code_citations"] == [
            {
                "title": "26",
                "chapter": "51",
                "section": section,
                "citation": citation,
                "action_verb": verb,
            }
            for section, citation, verb in [
                ("", "Title 26, Chapter 51", "adds"),
                ("201", "26-51-201", "amends"),
                ("202", "26-51-202", "references"),
            ]
        ]
        for code in ("26-51-201", "§ 26-51-201", "26-51", "Title 26, Chapter 51"):
            scope = {"session_code": session.code}
            page = client.get("/api/bills", params={**scope, "code": code}).json()
            assert page["total"] == 1 and [b["id"] for b in page["bills"]] == [str(bill.id)]
            results = client.get(
                "/api/search/global", params={**scope, "types": "bills", "q": code}
            ).json()
            assert [h["id"] for h in results["hits"] if h["exact"]] == [f"bill:{bill.id}"]
        miss = client.get(
            "/api/bills", params={"code": "26-51-20", "session_code": session.code}
        ).json()
        assert miss["total"] == 0
        assert client.get("/api/bills", params={"code": "2025-01-15"}).status_code == 422
        # A metadata correction may invalidate previously trusted text after indexing.
        near.pdf_url = "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB1002.pdf"
        await db.commit()
        assert client.get(f"/api/bills/{other.id}").json()["code_citations"] == []
        assert (
            client.get(
                "/api/bills", params={"code": "26-510", "session_code": session.code}
            ).json()["total"]
            == 0
        )
        hits = client.get(
            "/api/search/global",
            params={"q": "26-510-201", "types": "bills", "session_code": session.code},
        ).json()["hits"]
        assert not hits
    finally:
        await db.execute(delete(Session).where(Session.id == session.id))
        await db.commit()
