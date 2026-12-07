"""Meetings and agendas link to the committee row of the session in effect on
their date (2026-10-27 relink), not to the newest session's row."""

import datetime
import uuid

import pytest

from legtrack_platform.workers.arkleg_ingester import CommitteeLinker, _ensure_session

D = datetime.date
CT = datetime.timezone(datetime.timedelta(hours=-5))

STARTS = [D(2025, 1, 13), D(2026, 4, 8), D(2026, 5, 4), D(2027, 1, 11)]
R25, F26, S26, R27 = "r25", "f26", "s26", "r27"


def _at(y: int, m: int, d: int, hour: int = 10) -> datetime.datetime:
    return datetime.datetime(y, m, d, hour, tzinfo=CT)


def _linker(rows: dict[str, list[tuple[datetime.date, str]]]) -> CommitteeLinker:
    return CommitteeLinker(STARTS, rows, {"C1": R27, "C2": R27, "C3": "cur3"})


ALL = [(D(2025, 1, 13), R25), (D(2026, 4, 8), F26), (D(2026, 5, 4), S26), (D(2027, 1, 11), R27)]


def test_links_to_session_in_effect_on_meeting_date() -> None:
    link = _linker({"C1": ALL})
    assert link("C1", _at(2025, 3, 1)) == R25
    assert link("C1", _at(2026, 4, 8)) == F26
    assert link("C1", _at(2026, 5, 3)) == F26
    assert link("C1", _at(2026, 10, 27)) == S26
    assert link("C1", _at(2027, 2, 1)) == R27


def test_uses_central_date_not_utc() -> None:
    link = _linker({"C1": ALL})
    # 2026-05-03 23:30 Central is already May 4 in UTC.
    late = datetime.datetime(2026, 5, 4, 4, 30, tzinfo=datetime.UTC)
    assert link("C1", late) == F26


def test_before_earliest_session_takes_earliest() -> None:
    link = _linker({"C1": ALL})
    assert link("C1", _at(2023, 6, 1)) == R25


def test_falls_back_to_latest_earlier_session_with_a_row() -> None:
    # No 2026S1 row for this code: interim meetings land on 2026F.
    link = _linker({"C2": [(D(2025, 1, 13), R25), (D(2026, 4, 8), F26), (D(2027, 1, 11), R27)]})
    assert link("C2", _at(2026, 10, 27)) == F26


def test_no_dated_row_keeps_current_session_row() -> None:
    link = _linker({"C3": [(D(2027, 1, 11), "late3")]})
    assert link("C3", _at(2026, 10, 27)) == "cur3"
    assert link("C9", _at(2026, 10, 27)) is None


def test_without_session_dates_links_to_current_session() -> None:
    link = CommitteeLinker([], {}, {"C1": R27})
    assert link("C1", _at(2025, 3, 1)) == R27


@pytest.mark.asyncio
async def test_ensure_session_types_fiscal_codes(db) -> None:
    code = f"2098F{uuid.uuid4().hex[:4]}F"
    sess = await _ensure_session(db, code)
    assert sess.session_type == "fiscal"
    assert sess.name == "2098 Fiscal Session"
    await db.rollback()
