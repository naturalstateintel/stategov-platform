import hashlib
from uuid import uuid4

import pytest

from legtrack_platform.workers.ar_archive_recovery import plan_archive


@pytest.fixture(scope="session", autouse=True)
def _migrations():
    """Pure planner tests never connect to a database."""


def fixture_data():
    bill = {"id": str(uuid4()), "bill_id": "HB1", "session_code": "2025R", "jurisdiction": "AR"}
    fields = ["H", "HB", "1", "Test"] + [""] * 12 + ["HB1", "2025R"]
    measures = "|".join(fields).encode("utf-16")
    actions = "1|H|HB|1|Read|2025-01-01 12:00:00|Read first time|H||HB1|2025R".encode("utf-16")
    return bill, actions, measures


def plan(bill, actions, measures, **kw):
    return plan_archive(
        actions,
        measures,
        [bill],
        expected_actions_sha256=kw.get("sha", hashlib.sha256(actions).hexdigest()),
        expected_measures_sha256=hashlib.sha256(measures).hexdigest(),
    )


def test_exact_join_stable_identity_and_no_metadata_updates():
    b, a, m = fixture_data()
    p = plan(b, a, m)
    assert p == plan(b, a, m)
    assert p["summary"]["actions"] == 1
    assert p["summary"]["updates"] == p["summary"]["deletions"] == 0


def test_identical_occurrences_not_collapsed():
    b, a, m = fixture_data()
    a = (a.decode("utf-16") + "\n" + a.decode("utf-16")).encode("utf-16")
    p = plan(b, a, m)
    assert len({r["id"] for r in p["rows"]}) == 2
    assert p["summary"]["repeated_identical_occurrences"] == 1
    assert [r["sequence"] for r in p["rows"]] == [0, 1]


@pytest.mark.parametrize(
    "change", ["empty", "bad_date", "unknown_session", "unmatched", "wrong_width", "long_chamber"]
)
def test_bad_action_batch_refused(change):
    b, a, m = fixture_data()
    text = a.decode("utf-16")
    if change == "empty":
        text = ""
    elif change == "bad_date":
        text = text.replace("2025-01-01 12:00:00", "bad")
    elif change == "unknown_session":
        text = text.replace("2025R", "2027R")
    elif change == "unmatched":
        text = text.replace("|HB1|", "|HB2|")
    elif change == "wrong_width":
        text += "|extra"
    else:
        text = text.replace("|H||", "|" + "H" * 9 + "||")
    with pytest.raises(ValueError):
        plan(b, text.encode("utf-16"), m)


def test_checksum_refused():
    b, a, m = fixture_data()
    with pytest.raises(ValueError):
        plan(b, a, m, sha="0" * 64)


def test_wrong_jurisdiction_refused():
    b, a, m = fixture_data()
    b["jurisdiction"] = "MS"
    with pytest.raises(ValueError):
        plan(b, a, m)


def test_duplicate_measures_refused():
    b, a, m = fixture_data()
    m = (m.decode("utf-16") + "\n" + m.decode("utf-16")).encode("utf-16")
    with pytest.raises(ValueError):
        plan(b, a, m)
