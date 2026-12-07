"""Parser tests for the MS committee-schedule scraper.

Run against saved fixtures of the two live formats (House = Bootstrap grid,
Senate = <PRE> text block) so the parsing is locked down independently of the
network. The DB sync path is exercised by the live ingester.
"""

from __future__ import annotations

from pathlib import Path

from legtrack_platform.workers.ms_committee_schedule import (
    _meeting_key,
    _parse_time,
    entry_to_row,
    is_schedule_noise,
    parse_house_schedule,
    parse_senate_schedule,
)

FIXTURES = Path(__file__).parent / "fixtures"
HOUSE = (FIXTURES / "ms_house_committee_schedule.html").read_text(encoding="latin-1")
SENATE = (FIXTURES / "ms_senate_committee_schedule.html").read_text(encoding="latin-1")


def test_parse_time_house_and_senate_forms() -> None:
    assert _parse_time("1:00 PM") == (13, 0)
    assert _parse_time("08:00A") == (8, 0)
    assert _parse_time("10:00A") == (10, 0)
    assert _parse_time("12:00 PM") == (12, 0)  # noon
    assert _parse_time("12:30A") == (0, 30)  # midnight half-hour
    # Non-times (header label, WNM/TBA/BC) yield nothing → row skipped.
    assert _parse_time("Time") is None
    assert _parse_time("WNM") is None
    assert _parse_time("TBA") is None


def test_house_schedule_parses_committees_dates_rooms() -> None:
    entries = parse_house_schedule(HOUSE)
    # 4 real meetings; the "Time/Room" header label row is skipped.
    assert len(entries) == 4
    by_name = {e.name: e for e in entries}
    gov = by_name["Select Committee on Government Efficiency"]
    assert gov.chamber == "H"
    assert gov.room == "113"
    assert (gov.meeting_dt.year, gov.meeting_dt.month, gov.meeting_dt.day) == (2026, 6, 3)
    assert (gov.meeting_dt.hour, gov.meeting_dt.minute) == (13, 0)
    # A row with a secondary line keeps it as a note.
    phhs = by_name["Public Health and Human Services"]
    assert phhs.note and "Rural Health Transformation" in phhs.note


def test_senate_schedule_parses_pre_block() -> None:
    entries = parse_senate_schedule(SENATE)
    assert len(entries) == 4
    first = entries[0]
    assert first.chamber == "S"
    assert first.room == "216"
    assert (first.meeting_dt.hour, first.meeting_dt.minute) == (8, 0)
    assert "PEER Oversight" in first.name
    # The centered title lines and the LEGEND footer never become entries.
    assert all("Mississippi" not in e.name for e in entries)
    assert all("LEGEND" not in e.name.upper() for e in entries)


def test_entry_to_row_shape_and_key() -> None:
    entry = parse_house_schedule(HOUSE)[0]
    row = entry_to_row(entry)
    assert row["jurisdiction"] == "MS"
    assert row["committee_id"] is None
    assert row["is_legislative"] is True
    assert str(row["arkleg_meeting_id"]).startswith("msched:")
    assert len(str(row["arkleg_meeting_id"])) <= 32  # arkleg_meeting_id is String(32)


def test_meeting_key_is_stable_and_distinct() -> None:
    house = parse_house_schedule(HOUSE)
    keys = [_meeting_key(e) for e in house]
    assert len(set(keys)) == len(keys)  # distinct per meeting
    # Stable across calls (deterministic hash, no time/random input).
    assert _meeting_key(house[0]) == _meeting_key(house[0])


def test_schedule_noise_filters_room_bookings_only() -> None:
    # Interim Senate rows are room bookings, not committee meetings.
    assert is_schedule_noise("Reserved all day for PEER Oversight Training")
    assert is_schedule_noise("Reserved for Stennis Institute until 1:00")
    # Real committee meetings are always kept.
    assert not is_schedule_noise("Public Health and Human Services")
    assert not is_schedule_noise("Select Committee on Government Efficiency")
    assert not is_schedule_noise("Judiciary A")


def test_house_row_with_note_renders_combined_description() -> None:
    phhs = next(
        e for e in parse_house_schedule(HOUSE)
        if e.name == "Public Health and Human Services"
    )
    desc = str(entry_to_row(phhs)["description"])
    assert desc.startswith("Public Health and Human Services")
    assert "—" in desc and "Rural Health Transformation" in desc


async def test_schedule_fetch_verifies_tls_and_a_bad_peer_changes_nothing(monkeypatch) -> None:
    """The scrape replaces stored rows, so the peer must be authenticated, and a
    failed handshake must stop the sync before it touches the database."""
    import ssl

    import httpx
    import pytest

    from legtrack_platform.workers import ms_committee_schedule as mod

    clients: list[httpx.AsyncClient] = []
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        c = real_client(*args, **kwargs)
        clients.append(c)
        return c

    async def untrusted_peer(c: httpx.AsyncClient, url: str) -> str:
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    def no_db():
        raise AssertionError("the sync reached the database")

    monkeypatch.setattr(mod.httpx, "AsyncClient", client)
    monkeypatch.setattr(mod, "_fetch", untrusted_peer)
    monkeypatch.setattr(mod, "session_scope", no_db)
    with pytest.raises(httpx.ConnectError):
        await mod.sync_ms_committee_schedule()
    (c,) = clients
    ctx = c._transport._pool._ssl_context
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
