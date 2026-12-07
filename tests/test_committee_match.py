"""Committee-name parsing/matching for the MS committee bill-load."""

from __future__ import annotations

from legtrack_platform.committee_match import (
    committees_from_referral,
    normalize_committee,
    referral_matches,
)


def test_committees_from_referral_single_and_multi() -> None:
    assert committees_from_referral("Referred To Public Health and Human Services") == [
        "Public Health and Human Services"
    ]
    # Same-day double-referral is ';'-separated in the source.
    assert committees_from_referral("Referred To Education;Appropriations A") == [
        "Education",
        "Appropriations A",
    ]


def test_committees_from_referral_ignores_non_referrals() -> None:
    assert committees_from_referral("Do Pass") == []
    assert committees_from_referral("Died In Committee") == []
    assert committees_from_referral(None) == []
    assert committees_from_referral("") == []


def test_normalize_collapses_division_and_punctuation() -> None:
    # The two MS sources name the same committee differently.
    assert normalize_committee("Judiciary, Division B") == normalize_committee("Judiciary B")
    assert normalize_committee("Public Health and Human Services") == "public health and human services"
    assert normalize_committee("Rules Committee") == "rules"
    assert normalize_committee(None) == ""


def test_referral_matches() -> None:
    assert referral_matches(
        "Public Health and Human Services",
        "Referred To Public Health and Human Services",
    )
    # Division-vs-letter naming still matches.
    assert referral_matches("Judiciary B", "Referred To Judiciary, Division B")
    # One side of a double-referral matches.
    assert referral_matches("Appropriations A", "Referred To Education;Appropriations A")
    # A different committee does not.
    assert not referral_matches("Education", "Referred To Public Health and Human Services")
    # No committee name / non-referral action never matches.
    assert not referral_matches("", "Referred To Education")
    assert not referral_matches("Education", "Do Pass")
