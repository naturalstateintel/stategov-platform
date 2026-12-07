from uuid import uuid4

import pytest
from sqlalchemy import delete

from legtrack_platform.models import Bill, Session
from legtrack_platform.subjects import (
    SUBJECT_CATALOG,
    VALID_SUBJECT_SLUGS,
    classify_bill_subjects,
    normalize_subjects,
)

# Public slugs and labels are shared with stategov-one F-126.
CASES = [
    ("taxation", "Taxation & Revenue", "millage"),
    ("appropriations", "Appropriations & Budget", "reappropriations"),
    ("municipalities", "Municipalities", "incorporated towns"),
    ("counties", "Counties", "QUORUM COURTS"),
    ("higher-education", "Higher Education", "endowments"),
    ("k-12-education", "K-12 Education", "educational freedom accounts"),
    ("healthcare", "Healthcare", "pharmacists"),
    ("insurance", "Insurance", "underwriting"),
    ("agriculture", "Agriculture & Forestry", "poultry"),
    ("utilities", "Utilities & Energy", "lineworkers"),
    ("transportation", "Transportation & Highways", "railroads"),
    ("real-estate", "Real Estate & Property", "restrictive covenants"),
    ("judiciary", "Courts & Judiciary", "public defenders"),
    ("public-safety", "Public Safety & Corrections", "sentencing"),
    ("elections", "Elections & Ethics", "redistricting"),
    ("labor", "Labor & Workforce", "workers\u2019 compensation"),
    ("commerce", "Business & Commerce", "economic development"),
    ("banking", "Banking & Finance", "credit unions"),
    ("environment", "Environment & Natural Resources", "water quality"),
    ("human-services", "Human Services", "foster care"),
    ("veterans", "Veterans & Military", "national guard"),
    ("state-agencies", "State Agencies & Procurement", "public servants"),
    ("technology", "Technology & Telecom", "data centers"),
    ("alcohol-tobacco-gaming", "Alcohol, Tobacco & Gaming", "lotteries"),
    ("constitutional-rules", "Constitutional & Rules", "sine die"),
    ("commemorations", "Commemorations & Honors", "in respectful memory"),
]


@pytest.mark.parametrize(("slug", "label", "phrase"), CASES)
def test_subject_contract(slug, label, phrase):
    assert SUBJECT_CATALOG[slug] == label
    assert normalize_subjects([label.upper(), slug, label]) == [slug]
    assert classify_bill_subjects(phrase) == [slug]


def test_normalization_and_catalog_order():
    expected = [slug for slug, _, _ in CASES]
    assert list(SUBJECT_CATALOG) == expected
    assert set(expected) == VALID_SUBJECT_SLUGS
    assert normalize_subjects(list(reversed(expected)) + expected) == expected
    assert normalize_subjects([" courts AND judiciary ", "K 12 Education", "nope", None]) == [
        "k-12-education",
        "judiciary",
    ]
    assert normalize_subjects("Agriculture & Forestry") == ["agriculture"]
    assert normalize_subjects(None) == []


def test_whole_words_and_bill_fields():
    assert classify_bill_subjects("Quorum Court") == ["counties"]
    assert classify_bill_subjects("Quorum Court and District Court") == ["counties", "judiciary"]
    assert classify_bill_subjects("taxidermy courthouse embankment lotteriesque") == []
    assert classify_bill_subjects(None, None, None, None) == []
    assert classify_bill_subjects("Sheriffs", "Zoning", "Taxable property", "Joint Budget") == [
        "taxation",
        "appropriations",
        "real-estate",
        "public-safety",
    ]
    assert classify_bill_subjects("quorum", "court") == ["judiciary"]


async def test_catalog_filters_pagination_and_detail(db, endpoint_client):
    catalog = endpoint_client.get("/api/bills/subjects")
    assert catalog.status_code == 200
    assert catalog.json() == [dict(slug=slug, label=label) for slug, label, _ in CASES]

    session = Session(code=uuid4().hex, year=2026, session_type="regular", name="Subject test")
    db.add(session)
    await db.flush()
    tags = [["taxation", "counties"], ["alcohol-tobacco-gaming"], [], ["taxation"]]
    bills = [
        Bill(
            session_id=session.id,
            bill_id=f"HB{i}",
            chamber="H",
            bill_type="HB",
            bill_number=i,
            subjects=subjects,
        )
        for i, subjects in enumerate(tags, 1)
    ]
    db.add_all(bills)
    await db.commit()
    try:
        params = [("session_code", session.code), ("sort", "bill_id")]
        filters = [
            *params,
            ("subject", "counties,Alcohol, Tobacco & Gaming"),
            ("subject", "Taxation and Revenue"),
            ("subject", "unknown,taxation"),
        ]
        page = endpoint_client.get("/api/bills", params=[*filters, ("limit", 1), ("offset", 1)])
        assert page.status_code == 200
        assert page.json()["total"] == 3
        assert [(b["bill_id"], b["subjects"]) for b in page.json()["bills"]] == [
            ("HB2", ["alcohol-tobacco-gaming"])
        ]
        assert endpoint_client.get("/api/bills", params=params).json()["total"] == 4
        assert (
            endpoint_client.get("/api/bills", params=[*params, ("subject", "gaming")]).status_code
            == 422
        )
        assert (
            endpoint_client.get("/api/bills", params=[*filters, ("chamber", "S")]).json()["total"]
            == 0
        )
        for bill in bills:
            detail = endpoint_client.get(f"/api/bills/{bill.id}")
            assert detail.status_code == 200
            assert detail.json()["subjects"] == bill.subjects
    finally:
        await db.execute(delete(Session).where(Session.id == session.id))
        await db.commit()
