"""Tests for the deterministic amendment triage signal (W79A).

Unit tests drive `classify_amendment_text` with Arkansas BLR drafting grammar.
The anti-false-negative block pins the safety bias: negation, modal, and number
changes never come back as cosmetic or technical.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import asyncpg
import pytest
import pytest_asyncio

from legtrack_platform.amendment_triage import AmendmentTriage, classify_amendment_text
from tests.conftest import TEST_DB_DSN

HOUSE_HEADER = (
    "*XYZ123* 03/10/2025 10:15:20 AM XYZ123\n"
    "Stricken language would be deleted from and underlined language would be added.\n"
    "Hall of the House of Representatives\n"
    "95th General Assembly - Regular Session, 2025\n"
    "Amendment No. 1 to House Bill No. 1001\n"
    "Amend House Bill No. 1001 as originally introduced:\n"
)
SENATE_HEADER = (
    "*ABC045* 02-17-2025 14:02:11 ABC045\n"
    "State of Arkansas\n"
    "95th General Assembly - Regular Session, 2025\n"
    "Amendment No. 2 to Senate Bill No. 210\n"
    "Amend Senate Bill No. 210 as engrossed on 02-12-2025:\n"
)


def _triage(body: str, header: str = HOUSE_HEADER) -> AmendmentTriage:
    result = classify_amendment_text(header + body)
    assert result is not None
    return result


def _edit(old: str, new: str, line: int = 14) -> str:
    return f'Page 2, line {line}, delete "{old}" and substitute "{new}"\n'


# ---------------------------------------------------------------------------
# Empty input
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", [None, "", "   ", "\n\t \n"])
def test_none_or_blank_returns_none(text: str | None) -> None:
    assert classify_amendment_text(text) is None


def test_only_stamp_and_legend_returns_none() -> None:
    text = (
        "*XYZ123* 03/10/2025 10:15:20 AM XYZ123\n"
        "Stricken language would be deleted from and underlined language would be added.\n"
    )
    assert classify_amendment_text(text) is None


# ---------------------------------------------------------------------------
# Cosmetic
# ---------------------------------------------------------------------------


def test_house_cosponsor_only_is_cosmetic() -> None:
    t = _triage("Add Representatives Doe and Roe as cosponsors of the bill.\n")
    assert t.level == "cosmetic"
    assert t.label == "Cosmetic"
    assert t.reasons == ["Cosponsor change"]
    assert t.operation_count == 1
    assert t.summary_line == "Cosmetic only: cosponsor change."


def test_senate_cosponsor_add_and_remove_is_cosmetic() -> None:
    t = _triage(
        "Add Senator Doe as a cosponsor of the bill.\nAND\nRemove Senator Roe as a cosponsor.\n",
        header=SENATE_HEADER,
    )
    assert t.level == "cosmetic"
    assert t.reasons == ["Cosponsor change"]
    assert t.operation_count == 2


def test_sponsor_line_edit_is_cosmetic() -> None:
    t = _triage(
        'Page 1, line 9, delete "Representative Doe" and substitute "Representatives Doe and Roe"\n'
    )
    assert t.level == "cosmetic"
    assert t.reasons == ["Cosponsor change"]


def test_cosponsor_plus_body_edit_is_never_downgraded() -> None:
    t = _triage(
        "Add Senator Doe as a cosponsor of the bill.\n"
        "AND\n" + _edit("shall", "may") + "AND\n" + _edit("$250,000", "$1,500,000", line=20)
    )
    assert t.level == "substantive"
    assert "Cosponsor change" not in t.reasons
    assert t.reasons[0] == "Dollar or appropriation change"
    assert "Negation or mandate flip" in t.reasons
    assert t.operation_count == 3


@pytest.mark.parametrize(("old", "new"), [("teh", "the"), ("recieve", "receive")])
def test_typo_fix_is_cosmetic(old: str, new: str) -> None:
    t = _triage(_edit(old, new))
    assert t.level == "cosmetic"
    assert t.reasons == ["Typo or punctuation fix"]
    assert t.operation_count == 1


def test_typo_inside_phrase_and_punctuation_fix_are_cosmetic() -> None:
    t = _triage(
        _edit("teh department", "the department")
        + "AND\n"
        + 'Page 3, line 2, delete "," and substitute ";"\n'
    )
    assert t.level == "cosmetic"
    assert t.reasons == ["Typo or punctuation fix"]
    assert t.operation_count == 2


def test_curly_quotes_parse_like_straight_quotes() -> None:
    t = _triage("Page 2, line 14, delete “recieve” and substitute “receive”\n")
    assert t.level == "cosmetic"


# ---------------------------------------------------------------------------
# Anti-false-negative: these must always be substantive
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("shall", "shall not", "Negation or mandate flip"),
        ("shall not", "shall", "Negation or mandate flip"),
        ("may", "shall", "Negation or mandate flip"),
        ("shall", "may", "Negation or mandate flip"),
        ("include", "exclude", "Negation or mandate flip"),
        ("and", "or", "Negation or mandate flip"),
        ("5%", "6%", "Number or rate change"),
        ("5", "6", "Number or rate change"),
        ("thirty", "sixty", "Number or rate change"),
        ("$250,000", "$1,500,000", "Dollar or appropriation change"),
        ("July 1, 2025", "January 1, 2026", "Effective date or timing"),
        ("26-51-201", "26-51-202", "Code section change"),
    ],
)
def test_negation_modal_and_number_changes_are_substantive(old: str, new: str, reason: str) -> None:
    t = _triage(_edit(old, new))
    assert t.level == "substantive", (old, new, t)
    assert reason in t.reasons


def test_inserting_not_is_substantive() -> None:
    t = _triage('Page 2, line 14, after "shall" insert "not"\n')
    assert t.level == "substantive"
    assert "Negation or mandate flip" in t.reasons


def test_deleting_not_is_substantive() -> None:
    t = _triage('Page 2, line 14, delete "not"\n')
    assert t.level == "substantive"
    assert "Negation or mandate flip" in t.reasons


@pytest.mark.parametrize(
    ("old", "new"),
    [("license", "licensee"), ("lessor", "lessee"), ("his", "her"), ("may", "way")],
)
def test_near_spelling_word_changes_are_never_cosmetic(old: str, new: str) -> None:
    assert _triage(_edit(old, new)).level != "cosmetic"


def test_typo_claim_with_real_change_is_substantive() -> None:
    t = _triage("To correct a typographical error:\n" + _edit("shall", "shall not"))
    assert t.level == "substantive"


# ---------------------------------------------------------------------------
# Substantive triggers
# ---------------------------------------------------------------------------


def test_strike_all_is_substantive() -> None:
    t = _triage(
        "Delete everything after the enacting clause and substitute the following:\n"
        '"SECTION 1. The department shall publish guidance."\n'
    )
    assert t.level == "substantive"
    assert t.reasons[0] == "Strike-all rewrite"
    assert t.summary_line.startswith("Substantive: strike-all rewrite")


def test_appropriation_change_is_substantive() -> None:
    t = _triage(
        'Page 2, line 5, delete "$250,000" and substitute "$1,500,000"\n'
        "AND\n"
        'Page 2, line 6, delete "general revenue" and substitute "special revenue"\n'
    )
    assert t.level == "substantive"
    assert t.reasons[0] == "Dollar or appropriation change"


def test_appropriately_renumber_is_not_an_appropriation() -> None:
    t = _triage("Page 4, line 1, appropriately renumber the subsequent sections\n")
    assert t.level == "technical"
    assert "Dollar or appropriation change" not in t.reasons


def test_emergency_clause_is_substantive() -> None:
    t = _triage(
        "Page 5, after line 30, insert the following:\n"
        '"SECTION 9. EMERGENCY CLAUSE. It is found and determined by the General Assembly '
        'that the program is essential; therefore, an emergency is declared to exist."\n'
    )
    assert t.level == "substantive"
    assert "Emergency clause" in t.reasons


def test_effective_date_and_sunset_are_substantive() -> None:
    t = _triage(
        "Page 3, delete lines 10 through 12 and substitute the following:\n"
        '"(c) This section expires on June 30, 2029, and has no effective date before '
        'January 1, 2026."\n'
    )
    assert t.level == "substantive"
    assert "Effective date or timing" in t.reasons


def test_code_section_citation_is_substantive() -> None:
    t = _triage('Page 1, line 18, after "Arkansas Code" insert "§ 26-51-201"\n')
    assert t.level == "substantive"
    assert "Code section change" in t.reasons


def test_date_stamps_are_not_code_citations() -> None:
    # SENATE_HEADER carries 02-17-2025 and 02-12-2025, which look like A.C.A.
    t = _triage("Add Senator Doe as a cosponsor of the bill.\n", header=SENATE_HEADER)
    assert t.level == "cosmetic"


def test_new_section_and_penalty_are_substantive() -> None:
    t = _triage(
        "Add an additional section to read as follows:\n"
        '"SECTION 4. A person who violates this section commits a Class A misdemeanor."\n'
    )
    assert t.level == "substantive"
    assert t.reasons[:2] == ["Adds or removes section", "Policy or penalty change"]


def test_section_deletion_with_renumber_stays_substantive() -> None:
    t = _triage("Delete Section 3 in its entirety and appropriately renumber the sections\n")
    assert t.level == "substantive"
    assert "Adds or removes section" in t.reasons


def test_three_phrase_edits_are_multiple_text_edits() -> None:
    t = _triage(
        _edit("department", "division", line=3)
        + "AND\n"
        + _edit("publish", "post", line=7)
        + "AND\n"
        + _edit("guidance", "rules", line=9)
    )
    assert t.level == "substantive"
    assert t.reasons == ["Multiple text edits"]
    assert t.operation_count == 3
    assert t.summary_line == "Substantive: multiple text edits across 3 edits."


def test_deleted_line_range_is_language_change() -> None:
    t = _triage("Page 1, delete lines 23 through 30\n")
    assert t.level == "substantive"
    assert t.reasons == ["Language change"]


def test_unrecognized_text_is_never_cosmetic() -> None:
    t = classify_amendment_text("SECTION 1. Real amendment text. 1")
    assert t is not None
    assert t.level == "substantive"
    assert t.reasons == ["Unrecognized edit format"]
    assert t.operation_count == 0


def test_reasons_are_capped_ordered_and_unique() -> None:
    t = _triage(
        "Delete everything after the enacting clause and substitute the following:\n"
        '"SECTION 1. There is appropriated $500,000 from general revenue. '
        "Arkansas Code 26-51-201 is amended. A violation is a felony. "
        'This act takes effect July 1, 2025. EMERGENCY CLAUSE."\n'
    )
    assert t.reasons == [
        "Strike-all rewrite",
        "Dollar or appropriation change",
        "Emergency clause",
        "Effective date or timing",
    ]
    assert len(set(t.reasons)) == len(t.reasons)


# ---------------------------------------------------------------------------
# Technical
# ---------------------------------------------------------------------------


def test_section_renumbering_is_technical() -> None:
    t = _triage(_edit("SECTION 5.", "SECTION 4.", line=1) + "AND\n" + _edit("(c)", "(b)", line=12))
    assert t.level == "technical"
    assert t.reasons == ["Section renumbering"]
    assert t.label == "Technical"


def test_cross_reference_cleanup_is_technical() -> None:
    t = _triage(
        "Page 3, line 8, correct the internal cross-reference\n"
        "AND\n" + _edit("subsection (a)", "subsection (b)", line=8)
    )
    assert t.level == "technical"
    assert t.reasons == ["Section renumbering", "Cross-reference cleanup"]


def test_short_phrase_edit_is_technical() -> None:
    t = _triage(_edit("the department", "the division"))
    assert t.level == "technical"
    assert t.reasons == ["Minor phrasing edit"]
    assert t.summary_line == "Technical: minor phrasing edit."


def test_classifier_is_deterministic() -> None:
    body = _edit("shall", "may") + "AND\nAdd Senator Doe as a cosponsor.\n"
    assert _triage(body) == _triage(body)


# ---------------------------------------------------------------------------
# API integration
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def seeded_sessions():
    ids: list[uuid.UUID] = []
    yield ids
    if not ids:
        return
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM sessions WHERE id = ANY($1::uuid[])", ids)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_bill_detail_and_amendment_text_expose_triage(
    endpoint_client, seeded_sessions
) -> None:
    run = uuid.uuid4().hex[:8]
    sess_code = f"T{run}"
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    am_sub, am_cos, am_err, am_none = (uuid.uuid4() for _ in range(4))
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    sub_text = HOUSE_HEADER + _edit("shall", "shall not")
    cos_text = HOUSE_HEADER + "Add Representative Doe as a cosponsor of the bill.\n"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
            "VALUES ($1,'AR',$2,2025,'regular','Triage Test')",
            sess,
            sess_code,
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,'HB1001','H','HB',1001,'Triage Bill')",
            bill,
            sess,
        )
        for am_id, chamber, num in (
            (am_sub, "H", "1"),
            (am_cos, "H", "2"),
            (am_err, "S", "1"),
            (am_none, "S", "2"),
        ):
            await conn.execute(
                "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status, filed_date) "
                "VALUES ($1,$2,$3,$4,'filed',$5)",
                am_id,
                bill,
                chamber,
                num,
                date(2025, 3, 1),
            )
        for am_id, body, status in (
            (am_sub, sub_text, "ok"),
            (am_cos, cos_text, "ok"),
            (am_err, "", "error"),
        ):
            await conn.execute(
                "INSERT INTO amendment_texts "
                "(id, amendment_id, text_content, page_count, extract_status, extracted_at) "
                "VALUES ($1,$2,$3,1,$4,$5)",
                uuid.uuid4(),
                am_id,
                body,
                status,
                now,
            )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}")
    assert resp.status_code == 200, resp.text
    by_des = {a["designation"]: a for a in resp.json()["amendments"]}

    assert by_des["H1"]["has_text"] is True
    assert by_des["H1"]["triage"]["level"] == "substantive"
    assert by_des["H1"]["triage"]["label"] == "Substantive"
    assert "Negation or mandate flip" in by_des["H1"]["triage"]["reasons"]
    assert by_des["H1"]["triage"]["operation_count"] == 1

    assert by_des["H2"]["has_text"] is True
    assert by_des["H2"]["triage"] == {
        "level": "cosmetic",
        "label": "Cosmetic",
        "reasons": ["Cosponsor change"],
        "summary_line": "Cosmetic only: cosponsor change.",
        "operation_count": 1,
    }

    for des in ("S1", "S2"):
        assert by_des[des]["has_text"] is False
        assert by_des[des]["triage"] is None

    resp = endpoint_client.get(f"/api/bills/{sess_code}/HB1001/amendments/H/1/text")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["text"] == sub_text
    assert body["triage"]["level"] == "substantive"
    assert body["triage"] == by_des["H1"]["triage"]

    resp = endpoint_client.get(f"/api/bills/{sess_code}/HB1001/amendments/H/2/text")
    assert resp.status_code == 200, resp.text
    assert resp.json()["triage"]["level"] == "cosmetic"
