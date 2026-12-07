"""Reading ArkLeg action text: important actions and amendment references.

Every string below is real ArkLeg action text (2025R / 2026F), copied from
bill_actions, so a regex change that drifts from what ArkLeg writes fails
here first.
"""

import pytest

from legtrack_platform.action_signals import (
    amendment_refs,
    classify_amendment_action,
    classify_important_action,
)

# (acting chamber, action text, expected kind, expected label); None = routine.
IMPORTANT_CASES = [
    # SB615 2025R, the Bar demo bill, in order.
    ("S", "Filed", None, None),
    (
        "S",
        "Read first time, rules suspended, read second time, referred to INSURANCE & COMMERCE - SENATE",
        None,
        None,
    ),
    (
        "S",
        "Returned by the Committee with the recommendation that it Do Pass as amended, Amendment # 1",
        None,
        None,
    ),
    ("S", "Placed on second reading for purpose of amendment.", None, None),
    (
        "S",
        "Amendment # 1 read the first time, rules suspended, read the second time and adopted, ordered engrossed.",
        "amendment_adopted",
        "Senate Amendment 1 adopted",
    ),
    ("S", "REPORTED CORRECTLY ENGROSSED", "engrossed", "Engrossed: amended bill text is ready"),
    ("S", "Read the third time and failed.", "failed", "Failed in the Senate"),
    (
        "S",
        "Motion to Expunge the Vote by which SB615 failed. Motion Carried.",
        "vote_expunged",
        "Failed vote expunged, so the bill can be voted on again",
    ),
    ("S", "Rules suspended.", "rules_suspended", "Rules suspended in the Senate"),
    ("S", "Died on Senate Calendar at Sine Die adjournment.", None, None),
    # Failed votes and motions.
    ("S", "Emergency Clause failed of adoption.", "failed", "Emergency clause failed in the Senate"),
    ("S", "Upon Sounding of the Ballot HB1001 failed.", "failed", "Failed in the Senate"),
    ("S", "Read third time and failed of adoption.", "failed", "Failed in the Senate"),
    (
        "H",
        "Returned by the Committee with the recommendation that it do not pass.",
        "failed",
        "Committee recommends do not pass",
    ),
    (
        "S",
        "Motion to Extract HB1001 from Committee. Motion Failed.",
        "failed",
        "Motion to pull the bill out of committee failed",
    ),
    (
        "H",
        "Upon Motion, Reconsideraton Failed to Pass - 4/1/2025 1:22:22 PM",
        "failed",
        "Motion to reconsider failed",
    ),
    ("H", "Amendment No. 1 failed of adoption.", "failed", "House Amendment 1 failed"),
    ("S", "Motion for Clincher. Motion Failed.", None, None),
    # Expunge variants.
    (
        "S",
        "Motion to Expunge the Vote by which the Emergency Clause failed of adoption. Motion carried.",
        "vote_expunged",
        "Emergency clause vote expunged",
    ),
    (
        "S",
        "Motion to Expunge the Vote by which HB1001 failed to pass. Motion failed.",
        "vote_expunged",
        "Motion to expunge the vote failed",
    ),
    ("H", "The vote by which HB1001 Passed was expunged.", "vote_expunged", "Passing vote expunged"),
    # Re-referrals and calendars.
    ("S", "Re-referred to JOINT BUDGET COMMITTEE", "re_referred", "Re-referred to JOINT BUDGET COMMITTEE"),
    (
        "H",
        "Re-referred to the Committee on JUDICIARY COMMITTEE- HOUSE",
        "re_referred",
        "Re-referred to JUDICIARY COMMITTEE- HOUSE",
    ),
    (
        "H",
        "Transfer to the Committee on EDUCATION COMMITTEE- HOUSE",
        "re_referred",
        "Moved to EDUCATION COMMITTEE- HOUSE",
    ),
    ("H", "Speaker Transfer to the CALENDAR", "placed_on_calendar", "Placed on the House calendar"),
    (
        "S",
        "Read the first time, rules suspended, read the second time and placed on the calendar.",
        "placed_on_calendar",
        "Placed on the Senate calendar",
    ),
    (
        "S",
        "Withdrawn from Committee and placed on calendar.",
        "placed_on_calendar",
        "Pulled from committee and placed on the calendar",
    ),
    # Amendments adopted / concurred / withdrawn.
    (
        "H",
        "Amendment No. 1 & 2 read and adopted and the bill ordered engrossed.",
        "amendment_adopted",
        "House Amendments 1 and 2 adopted",
    ),
    (
        "H",
        "Senate amendment # 1 read and concurred in.",
        "amendment_adopted",
        "Senate Amendment 1 concurred in by the House",
    ),
    (
        "H",
        "Returned by the Committee with the recommendation that it do pass, concur in Senate Amendment No. 1, 2 & 3",
        None,
        None,
    ),
    (
        "S",
        "Withdrawn from Committee and placed on 2nd reading for purpose of amendment # 1",
        "withdrawn",
        "Pulled from committee to be amended",
    ),
    ("S", "Amendment #2 was withdrawn.", "withdrawn", "Senate Amendment 2 withdrawn"),
    ("S", "ORDERED ENGROSSED", "engrossed", "Engrossed: amended bill text is ready"),
    # Routine or already covered elsewhere.
    ("H", "WITHDRAWN BY AUTHOR", None, None),
    ("H", "Objection Withdrawn", None, None),
    ("S", "Returned to the House as Failed to Pass", None, None),
    ("H", "Returned from the Senate having failed to pass.", None, None),
    ("H", "RULES SUSPENDED", "rules_suspended", "Rules suspended in the House"),
    ("S", "Receded from Amendment No. 1", None, None),
    ("H", "REPORTED CORRECTLY ENROLLED", None, None),
]


@pytest.mark.parametrize("chamber,text,kind,label", IMPORTANT_CASES)
def test_classify_important_action(chamber, text, kind, label):
    got = classify_important_action(text, chamber)
    if kind is None:
        assert got is None, got
    else:
        assert got is not None
        assert (got.kind, got.label) == (kind, label)


def test_emergency_clause_failure_names_the_clause():
    got = classify_important_action("Read the third time and passed. Emergency clause failed.", "H")
    assert got is not None
    assert (got.kind, got.label) == ("failed", "Emergency clause failed in the House")


@pytest.mark.parametrize(
    "chamber,text,refs",
    [
        ("S", "Do Pass as amended, Amendment # 1", [("S", "1")]),
        ("H", "Amendment No. 1 & 2 read and adopted", [("H", "1"), ("H", "2")]),
        ("H", "Senate amendment # 1 read and concurred in.", [("S", "1")]),
        (
            "S",
            "House Amendment No. 1 & 2 read first time, rule suspended, read second time and concurred in.",
            [("H", "1"), ("H", "2")],
        ),
        ("H", "concur in Senate Amendment No. 1, 2 & 3", [("S", "1"), ("S", "2"), ("S", "3")]),
        ("S", "Amendment #02 was withdrawn.", [("S", "2")]),
        ("S", "Read the third time and failed.", []),
    ],
)
def test_amendment_refs(chamber, text, refs):
    assert amendment_refs(text, chamber) == refs


@pytest.mark.parametrize(
    "text,status",
    [
        # SB615: the committee recommends on Apr 3, the Senate adopts on Apr 7.
        ("Returned by the Committee with the recommendation that it Do Pass as amended, Amendment # 1", "recommended"),
        ("Amendment # 1 read the first time, rules suspended, read the second time and adopted, ordered engrossed.", "adopted"),
        ("Senate amendment # 1 read and concurred in.", "adopted"),
        ("Returned by the Committee with the recommendation that it do pass, concur in Senate Amendment No. 1", None),
        ("Amendment No. 1 failed of adoption.", "rejected"),
        ("Amendment #2 was withdrawn.", "withdrawn"),
        ("Withdrawn from Committee and placed on 2nd reading for purpose of amendment # 1", None),
        ("Placed on second reading for purpose of amendment.", None),
    ],
)
def test_classify_amendment_action(text, status):
    assert classify_amendment_action(text) == status
