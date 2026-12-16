"""Pure People DB logic: name identity, guardrails, parsers, keyterm ranking.

No database. DB-backed behavior lives in tests/test_people_db.py.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from legtrack_platform.people_context import KeyItem, rank_keyterms
from legtrack_platform.people_identity import (
    first_names_compatible,
    is_professional_anchor,
    name_match,
    normalize_name,
    normalize_org,
    org_matches,
    phonetic_key,
    title_matches,
)
from legtrack_platform.workers.people_research import (
    SearchHit,
    SelfIntro,
    SnippetVerifier,
    VerifiedClaim,
    accept_claim,
    build_queries,
    is_authoritative_url,
)
from legtrack_platform.workers.people_seed import (
    AR_CORE_AGENCIES,
    CsvDirectory,
    HtmlTableDirectory,
    JsonDirectory,
    guess_org_type,
    parse_ar_sos_lobbyist_rows,
)

# ---------------------------------------------------------------------------
# Normalization + phonetics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Sen. Jonathan Dismang, Jr.", "jonathan dismang"),
        ("Representative  Jane  Q. Doe", "jane doe"),
        ("DISMANG, Jonathan", "jonathan dismang"),
        ("José Ñúñez", "jose nunez"),
        ("Chris O\u2019Neal", "chris oneal"),
        ("Chairman", "chairman"),
        ("", ""),
    ],
)
def test_normalize_name(raw: str, expected: str) -> None:
    assert normalize_name(raw) == expected


def test_normalize_org_drops_boilerplate() -> None:
    assert normalize_org("Arkansas Department of Human Services") == "human services"
    assert normalize_org("WorkEd Consulting, LLC") == "worked consulting"
    assert normalize_org("The Arkansas Hospital Association, Inc.") == "hospital"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Dismang", "Dissmang"),
        ("Christensen", "Kristensen"),
        ("Phillips", "Filips"),
        ("Smith", "Smyth"),
    ],
)
def test_phonetic_key_folds_asr_variants(a: str, b: str) -> None:
    assert phonetic_key(f"Pat {a}") == phonetic_key(f"Pat {b}")


def test_phonetic_key_separates_different_names() -> None:
    assert phonetic_key("Jonathan Dismang") != phonetic_key("Jonathan Hammer")


def test_first_names_compatible() -> None:
    assert first_names_compatible("bill", "william")
    assert first_names_compatible("william", "bill")
    assert first_names_compatible("j", "jonathan")
    assert first_names_compatible("", "anyone")
    assert not first_names_compatible("mary", "william")


# ---------------------------------------------------------------------------
# name_match
# ---------------------------------------------------------------------------


def test_name_match_exact_and_alias() -> None:
    assert name_match("Jonathan Dismang", ["Jonathan Dismang"]).kind == "exact"
    m = name_match("Jon Dismang", ["Jonathan Dismang", "Jon Dismang"])
    assert m.kind == "alias"


def test_name_match_nickname_and_phonetic() -> None:
    assert name_match("Bill Sample", ["William Sample"]).kind == "nickname"
    m = name_match("Jonathan Dissmang", ["Jonathan Dismang"])
    assert m is not None and m.kind in ("phonetic", "fuzzy") and m.score >= 0.8


def test_name_match_surname_only_is_weak() -> None:
    m = name_match("Dismang", ["Jonathan Dismang"])
    assert m.kind == "surname" and m.score < 0.8


def test_name_match_rejects_different_first_name() -> None:
    assert name_match("Mary Dismang", ["Jonathan Dismang"]) is None
    # Honorific/surname aliases ("Rep. Smith" -> "smith") must not collide with
    # a full stated name carrying a different given name ("Craig Smith").
    assert name_match("Craig Smith", ["Mitchell Smith", "Representative Smith", "Smith"]) is None
    assert name_match("Smith", ["Mitchell Smith", "Representative Smith"]).kind == "surname"


def test_name_match_none_for_unrelated() -> None:
    assert name_match("Alex Hammer", ["Jonathan Dismang"]) is None


# ---------------------------------------------------------------------------
# org / title keys
# ---------------------------------------------------------------------------


def test_org_matches_acronym_and_alias() -> None:
    names = ["Arkansas Department of Human Services", "DHS"]
    assert org_matches("DHS", names)
    assert org_matches("Department of Human Services", names)
    assert org_matches("the Arkansas DHS", ["Arkansas DHS"])
    assert not org_matches("Department of Health", names)
    assert not org_matches(None, names)


def test_title_matches() -> None:
    assert title_matches("deputy director", ["Deputy Director of Policy"])
    assert title_matches("Director", ["Director"])
    assert not title_matches("lobbyist", ["Deputy Director"])


# ---------------------------------------------------------------------------
# Privacy / anchor guardrail
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("org", "title", "expected"),
    [
        ("Arkansas Department of Human Services", None, True),
        (None, "Deputy Director", True),
        ("WorkEd Consulting", None, True),
        (None, None, False),
        ("", "", False),
        ("myself", None, False),
        ("private citizen", None, False),
        (None, "concerned parent", False),
        (None, "resident of Conway", False),
        (None, "retired teacher", False),
        ("Conway residents", None, False),
    ],
)
def test_professional_anchor_guardrail(org, title, expected) -> None:
    assert is_professional_anchor(org, title) is expected


# ---------------------------------------------------------------------------
# AR SOS lobbyist parser
# ---------------------------------------------------------------------------


SOS_ROWS = [
    {
        "Lobbyist Name": "Jane Q. Doe",
        "Employer": "Capitol Strategies LLC",
        "Client Name": "Arkansas Hospital Association",
        "Registration Year": "2026",
        "Registration Date": "01/05/2026",
    },
    {
        "Lobbyist Name": "Jane Q. Doe",
        "Employer": "Capitol Strategies LLC",
        "Client Name": "Acme Widgets, Inc.",
        "Registration Year": "2026",
        "Registration Date": "01/05/2026",
    },
    {
        "lobbyist_first_name": "Sam",
        "lobbyist_last_name": "Roe",
        "firm": "",
        "clients": "University of Arkansas System; City of Conway",
        "year": "2025",
        "termination_date": "2025-06-30",
    },
    {"Lobbyist Name": "", "Client Name": "orphan row"},
]


def test_parse_ar_sos_groups_clients_and_separates_employer() -> None:
    regs = parse_ar_sos_lobbyist_rows(SOS_ROWS, source_url="https://example.gov/export.csv")
    assert len(regs) == 2
    doe = next(r for r in regs if r.lobbyist_name == "Jane Q. Doe")
    assert doe.employer == "Capitol Strategies LLC"
    assert [c.name for c in doe.clients] == ["Arkansas Hospital Association", "Acme Widgets, Inc."]
    assert {c.org_type for c in doe.clients} == {"association", "corporation"}
    assert doe.valid_from == date(2026, 1, 5)
    assert doe.valid_to == date(2026, 12, 31)
    assert doe.source_url == "https://example.gov/export.csv"
    roe = next(r for r in regs if r.lobbyist_name == "Sam Roe")
    assert roe.employer is None
    assert [c.org_type for c in roe.clients] == ["university", "municipality"]
    assert roe.valid_from == date(2025, 1, 1)
    assert roe.valid_to == date(2025, 6, 30)


def test_guess_org_type() -> None:
    assert guess_org_type("Capitol Strategies LLC") == "lobbying_firm"
    assert guess_org_type("Arkansas Department of Health") == "state_agency"
    assert guess_org_type("Arkansas State Chamber of Commerce") == "association"
    assert guess_org_type("Walmart Inc.") == "corporation"
    assert guess_org_type("Somebody") == "other"


# ---------------------------------------------------------------------------
# Agency directory adapters
# ---------------------------------------------------------------------------


def test_curated_agencies_are_orgs_only_and_parents_exist() -> None:
    names = {a.name for a in AR_CORE_AGENCIES}
    for needed in ("DHS", "ADE", "ADH", "DFA", "ARDOT", "AGFC", "ASP", "BLR", "Medicaid"):
        assert any(needed in a.aliases for a in AR_CORE_AGENCIES), needed
    for a in AR_CORE_AGENCIES:
        assert a.parent is None or a.parent in names
        assert a.official_url is None or a.official_url.startswith("https://")
    assert len(names) == len(AR_CORE_AGENCIES)


def test_csv_directory(tmp_path) -> None:
    p = tmp_path / "leaders.csv"
    p.write_text(
        "Agency,Acronym,Name,Title,Source URL,As Of\n"
        "Arkansas Department of Health,ADH,Pat Example,Secretary of Health,"
        "https://healthy.arkansas.gov/about,2026-11-01\n"
        "Bad Row,,,,,\n"
    )
    recs = list(CsvDirectory(p).records())
    assert len(recs) == 1
    r = recs[0]
    assert (r.person_name, r.title, r.agency) == (
        "Pat Example",
        "Secretary of Health",
        "Arkansas Department of Health",
    )
    assert r.agency_aliases == ["ADH"]
    assert r.as_of == date(2026, 11, 1)
    assert r.source_url == "https://healthy.arkansas.gov/about"


def test_json_directory_nested(tmp_path) -> None:
    p = tmp_path / "dir.json"
    p.write_text(
        json.dumps(
            {
                "agencies": [
                    {
                        "agency": "Bureau of Legislative Research",
                        "acronym": ["BLR"],
                        "source_url": "https://www.arkleg.state.ar.us/staff",
                        "leaders": [{"name": "Alex Staffer", "title": "Director"}],
                    }
                ]
            }
        )
    )
    (r,) = list(JsonDirectory(p).records())
    assert r.person_name == "Alex Staffer"
    assert r.agency_aliases == ["BLR"]
    assert r.source_url == "https://www.arkleg.state.ar.us/staff"


def test_html_table_directory_with_default_agency() -> None:
    html = """
    <table><tr><th>Name</th><th>Title</th></tr>
      <tr><td>Alex Staffer</td><td>Director</td></tr>
      <tr><td>Robin Analyst</td><td>Legislative Analyst</td></tr>
      <tr><td>broken</td></tr>
    </table>"""
    recs = list(
        HtmlTableDirectory(
            html,
            "https://www.arkleg.state.ar.us/blr",
            default_agency="Bureau of Legislative Research",
        ).records()
    )
    assert [r.person_name for r in recs] == ["Alex Staffer", "Robin Analyst"]
    assert all(r.agency == "Bureau of Legislative Research" for r in recs)
    assert all(r.source_url == "https://www.arkleg.state.ar.us/blr" for r in recs)


# ---------------------------------------------------------------------------
# Context pack ranking
# ---------------------------------------------------------------------------


def test_rank_keyterms_dedupes_orders_and_caps() -> None:
    items = [
        KeyItem("Senator Dismang", 99.5, "committee_chair"),
        KeyItem("senator  dismang", 80, "agenda_sponsor"),
        KeyItem("HB1001", 85, "agenda_bill"),
        KeyItem("DHS", 49, "agency"),
        KeyItem("Arkansas Department of Human Services", 50, "agency"),
        KeyItem("x", 100, "noise"),
        KeyItem("Alpha Lobbyist", 30, "registered_lobbyist"),
        KeyItem("Aardvark Lobbyist", 30, "registered_lobbyist"),
    ]
    out = rank_keyterms(items)
    assert out == [
        "Senator Dismang",
        "HB1001",
        "Arkansas Department of Human Services",
        "DHS",
        "Aardvark Lobbyist",
        "Alpha Lobbyist",
    ]
    assert rank_keyterms([KeyItem(f"Term {i:04d}", 1, "s") for i in range(1500)]) == [
        f"Term {i:04d}" for i in range(1000)
    ]


# ---------------------------------------------------------------------------
# Research worker pure guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "hosts", "ok"),
    [
        ("https://humanservices.arkansas.gov/about/leadership", set(), True),
        ("https://www.arkleg.state.ar.us/Bureau", set(), True),
        ("http://humanservices.arkansas.gov/", set(), False),
        ("https://www.linkedin.com/in/someone", set(), False),
        ("https://www.whitepages.com/name/x", set(), False),
        ("https://worked.example.com/team", set(), False),
        ("https://worked.example.com/team", {"worked.example.com"}, True),
        ("https://evil-worked.example.com.attacker.io/team", {"worked.example.com"}, False),
        ("not a url", set(), False),
    ],
)
def test_is_authoritative_url(url, hosts, ok) -> None:
    assert is_authoritative_url(url, hosts) is ok


INTRO = SelfIntro("Jane Dough", "Department of Human Services", "deputy director", "AR")


def test_accept_claim_requires_returned_url_name_and_second_key() -> None:
    url = "https://humanservices.arkansas.gov/leadership"
    good = VerifiedClaim(
        "Jane Doe",
        "Deputy Director",
        "Arkansas Department of Human Services",
        url,
        "Jane Doe, Deputy Director, Arkansas Department of Human Services",
    )
    assert accept_claim(INTRO, good, {url})
    # Invented URL.
    assert not accept_claim(INTRO, good, {"https://other.arkansas.gov"})
    # Excerpt never names the person.
    assert not accept_claim(
        INTRO, VerifiedClaim("Jane Doe", "Deputy Director", None, url, "Leadership team"), {url}
    )
    # Different person.
    assert not accept_claim(
        INTRO, VerifiedClaim("Mark Twain", "Deputy Director", None, url, "Mark Twain"), {url}
    )
    # Name only, no org or title agreement.
    assert not accept_claim(
        INTRO, VerifiedClaim("Jane Doe", "Chef", "Bakery", url, "Jane Doe, Chef"), {url}
    )


def test_build_queries_bounded() -> None:
    qs = build_queries(INTRO)
    assert 1 <= len(qs) <= 2
    assert '"Jane Dough"' in qs[0] and "Arkansas" in qs[0]


async def test_snippet_verifier_extracts_matching_name() -> None:
    hits = [
        SearchHit(
            "https://humanservices.arkansas.gov/leadership",
            "Leadership | Arkansas Department of Human Services",
            "Jane Doe serves as Deputy Director of the Arkansas Department of Human Services.",
        ),
        SearchHit("https://other.arkansas.gov/x", "Unrelated", "Bob Smith, Director of Parks"),
    ]
    claims = await SnippetVerifier().verify(INTRO, hits)
    assert len(claims) == 1
    assert claims[0].canonical_name == "Jane Doe"
    assert "Jane Doe" in claims[0].excerpt


def test_ar_sos_api_registrations_separate_firm_employer_from_clients_and_export_csv(
    tmp_path,
) -> None:
    import csv
    from datetime import date

    from legtrack_platform.workers.people_seed import (
        build_ar_sos_api_registrations,
        export_registrations_csv,
        parse_ar_sos_lobbyist_rows,
    )

    entries = [
        {
            "guid": "g-indv",
            "filerTypeCode": "INDV",
            "lobbyistType": "Individual",
            "firstName": "Mr. Max",
            "lastName": "Mickelson",
            "suffix": None,
            "name": "Mickelson, Mr. Max",
            "terminationDate": None,
        },
        {
            "guid": "g-firm",
            "filerTypeCode": "FIRM",
            "lobbyistType": "Firm",
            "name": "AxAdvocacy Government Relations",
            "terminationDate": None,
        },
        {
            "guid": "g-empty-firm",
            "filerTypeCode": "FIRM",
            "lobbyistType": "Firm",
            "name": "Empty Firm LLC",
            "terminationDate": None,
        },
    ]
    clients_by_guid = {
        "g-indv": [
            {"clientName": "University of Arkansas System", "affiliatedStartDate": "2026-01-12T00:00:00"}
        ],
        "g-firm": [
            {"clientName": "Arkansas Hospital Association", "affiliatedStartDate": "2026-02-01T00:00:00"},
            {"clientName": "Walmart Inc.", "affiliatedStartDate": "2026-02-05T00:00:00"},
        ],
    }
    employed_by_guid = {
        "g-firm": [
            {
                "firstName": "Harry",
                "lastName": "Stopher",
                "affiliatedStartDate": "2026-01-15T00:00:00",
                "affiliatedEndDate": None,
            }
        ],
        "g-empty-firm": [],
    }
    regs = build_ar_sos_api_registrations(2026, entries, clients_by_guid, employed_by_guid)
    assert len(regs) == 2
    indv, firm_emp = regs
    assert indv.lobbyist_name == "Max Mickelson"
    assert indv.employer is None
    assert [c.name for c in indv.clients] == ["University of Arkansas System"]
    assert indv.valid_from == date(2026, 1, 12)
    assert "guid=g-indv" in (indv.source_url or "")

    assert firm_emp.lobbyist_name == "Harry Stopher"
    assert firm_emp.employer == "AxAdvocacy Government Relations"
    assert [c.name for c in firm_emp.clients] == ["Arkansas Hospital Association", "Walmart Inc."]
    assert firm_emp.valid_from == date(2026, 1, 15)

    out_csv = tmp_path / "ar_sos_2026.csv"
    n_rows = export_registrations_csv(regs, out_csv)
    assert n_rows == 3
    parsed = parse_ar_sos_lobbyist_rows(csv.DictReader(out_csv.open(encoding="utf-8")))
    assert len(parsed) == 2
    by_name = {r.lobbyist_name: r for r in parsed}
    assert by_name["Harry Stopher"].employer == "AxAdvocacy Government Relations"
    assert len(by_name["Harry Stopher"].clients) == 2
