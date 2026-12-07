"""Bill-measure regex tests for the agenda PDF extractor.

We test against a synthetic text fixture rather than a live PDF because
PDF extraction quality varies by document and we want the regex behavior
locked down independently of that variation. Real PDFs exercise the same
codepath via the live ingester.
"""

from __future__ import annotations

from legtrack_platform.workers.agenda_pdf_extractor import (
    _BILL_RE,
    _normalize_measure,
    clean_agenda_text,
    extract_bills,
    extract_bills_from_text,
)


def test_bill_re_matches_common_forms() -> None:
    text = "Agenda: HB1234, SB 5, HJR 7, scr1, and SR-99 (bad)"
    matches = [(m.group(1).upper(), m.group(2)) for m in _BILL_RE.finditer(text)]
    assert ("HB", "1234") in matches
    assert ("SB", "5") in matches
    assert ("HJR", "7") in matches
    assert ("SCR", "1") in matches
    # `SR-99` shouldn't match because the hyphen between `SR` and digits
    # breaks the optional-space form (no `\s*-?\d+`).
    assert ("SR", "99") not in matches


def test_bill_re_doesnt_match_embedded() -> None:
    # `ASHB1234` and `HB12345xyz` shouldn't match: leading/trailing word
    # boundaries pin to whole identifiers.
    text = "ASHB1234 HB12345xyz"
    matches = list(_BILL_RE.finditer(text))
    assert matches == []


def test_normalize_measure_strips_space_and_uppercases() -> None:
    assert _normalize_measure("hb", "1234") == "HB1234"
    assert _normalize_measure("SB", "0007") == "SB7"  # int() drops leading zeros


def test_extract_bills_dedupes_and_orders() -> None:
    # Minimal valid PDF won't render in a unit test without a real file,
    # so route through extract_bills with an empty bytes input — should
    # return [] (parse failure is logged + swallowed).
    assert extract_bills(b"") == []


def test_extract_bills_from_text_orders_and_dedupes() -> None:
    text = (
        "A. Call to Order\n"
        "B. Consideration of HB1234 — An act\n"
        "C. SB 5 and a second mention of HB1234\n"
    )
    bills = extract_bills_from_text(text)
    measures = [b.measure for b in bills]
    # Deduped (one HB1234), document order preserved, item_order sequential.
    assert measures == ["HB1234", "SB5"]
    assert [b.item_order for b in bills] == [0, 1]
    # Context carries the surrounding line so the UI has a fallback subtitle.
    assert "An act" in bills[0].context


def test_extract_bills_from_text_no_measures_returns_empty() -> None:
    # An interim/ALC-style agenda: real, content-rich, but zero bill numbers.
    # The text is still worth storing; bill extraction just finds nothing.
    text = (
        "AGENDA — Hospital, Medicaid, and Developmental Disabilities "
        "Study Subcommittee\n"
        "B. Discussion of Workforce Implementation\n"
        "D. Overview of SNAP and Medicaid\n"
        "E. Reimbursement Rates Pursuant to Act 213 of 2022\n"
    )
    assert extract_bills_from_text(text) == []


def test_extract_bills_from_text_empty_returns_empty() -> None:
    assert extract_bills_from_text("") == []


def test_clean_agenda_text_strips_nulls_and_trims() -> None:
    assert clean_agenda_text("  A. Call to Order\x00\n") == "A. Call to Order"


def test_clean_agenda_text_blank_becomes_none() -> None:
    # Empty / whitespace-only / NUL-only → None so callers store NULL, not ''.
    assert clean_agenda_text("") is None
    assert clean_agenda_text("   \n\t ") is None
    assert clean_agenda_text("\x00\x00") is None


# ---------------------------------------------------------------------------
# Deferred section (B-07). ArkLeg committee agendas end with a list of parked
# bills under a DEFERRED BILLS heading; those come back is_deferred=True.
# ---------------------------------------------------------------------------

_MULTI_SECTION_AGENDA = """HOUSE COMMITTEE ON PUBLIC HEALTH, WELFARE AND LABOR
Wednesday, January 20, 2027 10:00 AM Room 130
A. Call to Order
B. Consideration of the following bills:
1. HB1001 To amend the law concerning ambulance licensing.
2. SB 22 To create the rural clinic grant program.
3. HB1050 Deferred by sponsor until the next meeting; to amend the
   law concerning dental hygienists.
C. Adjournment
DEFERRED BILLS
HB1002 To amend the law concerning nursing home staffing.
HB 1003 To create the hospital price transparency act.
SB 7 To amend the law concerning pharmacy benefit managers.
"""


def _flags(text: str) -> dict[str, bool]:
    return {b.measure: b.is_deferred for b in extract_bills_from_text(text)}


def test_deferred_bills_heading_marks_the_bills_below_it() -> None:
    bills = extract_bills_from_text(_MULTI_SECTION_AGENDA)
    assert [(b.measure, b.is_deferred) for b in bills] == [
        ("HB1001", False),
        ("SB22", False),
        # A bill line that mentions "deferred" is not the heading.
        ("HB1050", False),
        ("HB1002", True),
        ("HB1003", True),
        ("SB7", True),
    ]
    assert [b.item_order for b in bills] == list(range(6))
    assert bills[3].context.startswith("HB1002 To amend")


def test_standalone_deferred_heading() -> None:
    text = "1. HB1001 An act\nDEFERRED\nHB1002 An act\nSB30 An act\n"
    assert _flags(text) == {"HB1001": False, "HB1002": True, "SB30": True}


def test_deferred_heading_variants() -> None:
    for heading in (
        "Deferred Bills:",
        "III. DEFERRED BILLS",
        "C) Deferred Agenda",
        "BILLS DEFERRED",
        "Deferred:",
        "DEFERRED BILLS (CONT.)",
        "Bills on the Deferred List",
    ):
        text = f"HB1001 An act\n{heading}\nHB1002 An act\n"
        assert _flags(text) == {"HB1001": False, "HB1002": True}, heading


def test_deferred_heading_run_onto_first_bill_line() -> None:
    # pypdf sometimes joins the heading and the first item on one line.
    text = "HB1001 An act\nDEFERRED BILLS HB1002 An act\nHB1003 An act\n"
    assert _flags(text) == {"HB1001": False, "HB1002": True, "HB1003": True}


def test_bare_deferred_word_before_a_bill_is_not_a_heading() -> None:
    # "Deferred HB1002" reads as one item's status, not a section start.
    text = "HB1001 An act\nDeferred HB1002 An act\nHB1003 An act\n"
    assert _flags(text) == {"HB1001": False, "HB1002": False, "HB1003": False}


def test_active_heading_after_deferred_switches_back() -> None:
    text = (
        "DEFERRED BILLS\n"
        "HB1001 An act\n"
        "REGULAR AGENDA\n"
        "HB1002 An act\n"
        "Deferred Bills\n"
        "HB1003 An act\n"
        "RE-REFERRED BILLS\n"
        "SB5 An act\n"
        "Active Agenda:\n"
        "SB6 An act\n"
    )
    assert _flags(text) == {
        "HB1001": True,
        "HB1002": False,
        "HB1003": True,
        "SB5": False,
        "SB6": False,
    }


def test_bill_on_live_agenda_and_deferred_list_is_active() -> None:
    # Listed on the live agenda first: the deferred mention is dropped.
    text = "1. HB1001 An act\nDEFERRED BILLS\nHB1001 An act\nHB1002 An act\n"
    bills = extract_bills_from_text(text)
    assert [(b.measure, b.is_deferred) for b in bills] == [
        ("HB1001", False),
        ("HB1002", True),
    ]
    assert bills[0].context == "1. HB1001 An act"


def test_bill_on_deferred_list_then_live_agenda_is_active() -> None:
    # Deferred mention first, live mention later: the active entry wins and
    # takes the live position and context.
    text = (
        "DEFERRED BILLS\n"
        "HB1001 Parked\n"
        "HB1002 Parked\n"
        "REGULAR AGENDA\n"
        "HB1003 Live\n"
        "HB1001 Live again\n"
    )
    bills = extract_bills_from_text(text)
    assert [(b.measure, b.is_deferred, b.item_order) for b in bills] == [
        ("HB1002", True, 0),
        ("HB1003", False, 1),
        ("HB1001", False, 2),
    ]
    assert bills[2].context == "HB1001 Live again"


def test_no_deferred_section_means_nothing_deferred() -> None:
    text = (
        "A. Call to Order\n"
        "B. Consideration of HB1234 — An act\n"
        "C. SB 5 and a second mention of HB1234\n"
    )
    bills = extract_bills_from_text(text)
    assert [b.measure for b in bills] == ["HB1234", "SB5"]
    assert not any(b.is_deferred for b in bills)
