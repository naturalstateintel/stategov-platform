"""The ArkLeg workers' cadence: day and night intervals, the listing check
that triggers a fast poll, and the file cache a fast poll reuses."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from legtrack_platform.workers import arkleg_ftp, arkleg_ingester, cadence

CT = ZoneInfo("America/Chicago")


def test_interval_day_and_night():
    assert cadence.interval(180, 900, datetime(2027, 1, 12, 6, 0, tzinfo=CT)) == 180
    assert cadence.interval(180, 900, datetime(2027, 1, 12, 22, 59, tzinfo=CT)) == 180
    assert cadence.interval(180, 900, datetime(2027, 1, 12, 23, 0, tzinfo=CT)) == 900
    assert cadence.interval(180, 900, datetime(2027, 1, 12, 5, 59, tzinfo=CT)) == 900


def test_env_seconds(monkeypatch):
    monkeypatch.setenv("X_SECONDS", "120")
    assert cadence.env_seconds("X_SECONDS", 300) == 120
    monkeypatch.setenv("X_SECONDS", "5")
    assert cadence.env_seconds("X_SECONDS", 300) == 60
    monkeypatch.setenv("X_SECONDS", "soon")
    assert cadence.env_seconds("X_SECONDS", 300) == 300
    monkeypatch.delenv("X_SECONDS")
    assert cadence.env_seconds("X_SECONDS", 300) == 300


class FakeFtp:
    """SIZE and MDTM over the control connection, as FileZilla answers them."""

    def __init__(self, files):
        self.files = files  # name -> (size, mdtm, bytes)
        self.retrieved: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cwd(self, path):
        assert path == "/Session Information"

    def voidcmd(self, cmd):
        return "200 OK"

    def size(self, name):
        return self.files[name][0]

    def sendcmd(self, cmd):
        name = cmd.split(" ", 1)[1]
        return f"213 {self.files[name][1]}"


def test_listing_reads_size_and_modify_time():
    ftp = FakeFtp({"A.txt": (10, "20270112100500", b"a")})
    assert arkleg_ftp.listing(ftp, ("A.txt",)) == {"A.txt": (10, "20270112100500")}


def test_listing_tolerates_a_refused_command():
    import ftplib

    class Refuses(FakeFtp):
        def sendcmd(self, cmd):
            raise ftplib.error_perm("502 Command not implemented")

    ftp = Refuses({"A.txt": (10, "x", b"a")})
    assert arkleg_ftp.listing(ftp, ("A.txt",)) == {"A.txt": (10, None)}


@pytest.fixture
def fake_ftp(monkeypatch):
    files = {n: (100 + i, f"2027011210{i:02d}00", f"{n}-v1".encode()) for i, n in enumerate(arkleg_ingester.FILES_TO_SYNC)}
    ftp = FakeFtp(files)

    def fetch(f, name):
        f.retrieved.append(name)
        return f.files[name][2]

    monkeypatch.setattr(arkleg_ingester, "_connect", lambda: ftp)
    monkeypatch.setattr(arkleg_ftp, "fetch", fetch)
    monkeypatch.setattr(arkleg_ingester, "_FILE_CACHE", {})
    return ftp


def test_fast_fetch_downloads_only_changed_files(fake_ftp):
    files, sig, changed, fetched = arkleg_ingester._fetch_files(full=True)
    assert changed
    arkleg_ingester._FILE_CACHE.update(fetched)
    assert sorted(fake_ftp.retrieved) == sorted(arkleg_ingester.FILES_TO_SYNC)
    assert sig is not None
    fake_ftp.retrieved.clear()
    fake_ftp.files["ChamberActions.txt"] = (999, "20270112110000", b"actions-v2")
    files, sig2, changed, fetched = arkleg_ingester._fetch_files(full=False)
    assert changed
    arkleg_ingester._FILE_CACHE.update(fetched)
    assert fake_ftp.retrieved == ["ChamberActions.txt"]
    assert files["ChamberActions.txt"] == b"actions-v2"
    assert files["Committees.txt"] == b"Committees.txt-v1"
    assert sig2 != sig
    # ArkLeg rewrote a file with the same bytes: a new modify time, no change.
    fake_ftp.retrieved.clear()
    fake_ftp.files["Committees.txt"] = (fake_ftp.files["Committees.txt"][0], "20270112113000", b"Committees.txt-v1")
    _files, _sig, changed, _fetched = arkleg_ingester._fetch_files(full=False)
    assert fake_ftp.retrieved == ["Committees.txt"]
    assert not changed
    # A full poll downloads everything again, whatever the listing says.
    fake_ftp.retrieved.clear()
    arkleg_ingester._fetch_files(full=True)
    assert len(fake_ftp.retrieved) == len(arkleg_ingester.FILES_TO_SYNC)


def test_unknown_listing_has_no_signature():
    meta = {n: (None, None) for n in arkleg_ingester.FILES_TO_SYNC}
    assert arkleg_ingester._signature(meta) is None


@pytest.mark.asyncio
async def test_step_runs_full_then_fast_only_on_a_listing_change(fake_ftp, monkeypatch):
    monkeypatch.setenv("ARKLEG_FTP_PASSWORD", "x")
    monkeypatch.setenv("ARKLEG_FTP_TLS_SPKI_PIN", "x")
    from legtrack_platform.config import get_settings

    get_settings.cache_clear()
    calls: list[bool] = []

    async def poll_once(*, full=True):
        calls.append(full)
        _files, listing, _changed, fetched = arkleg_ingester._fetch_files(full=full)
        arkleg_ingester._FILE_CACHE.update(fetched)
        arkleg_ingester._last_listing = listing

    monkeypatch.setattr(arkleg_ingester, "poll_once", poll_once)
    monkeypatch.setattr(arkleg_ingester, "_last_listing", None)
    try:
        assert await arkleg_ingester.step(last_full_at=-float("inf")) == "full"
        import time

        now = time.monotonic()
        assert await arkleg_ingester.step(last_full_at=now) == "quiet"
        fake_ftp.files["ScheduledMeetings.txt"] = (1, "20270112120000", b"m2")
        assert await arkleg_ingester.step(last_full_at=now) == "fast"
        assert await arkleg_ingester.step(last_full_at=now) == "quiet"
        assert calls == [True, False]
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_fast_poll_skips_ingest_when_files_were_only_rewritten(fake_ftp, monkeypatch):
    monkeypatch.setenv("ARKLEG_FTP_PASSWORD", "x")
    monkeypatch.setenv("ARKLEG_FTP_TLS_SPKI_PIN", "x")
    from legtrack_platform.config import get_settings

    get_settings.cache_clear()
    arkleg_ingester._FILE_CACHE.update(arkleg_ingester._fetch_files(full=True)[3])

    def no_session():
        raise AssertionError("a rewrite with the same bytes must not open a database session")

    monkeypatch.setattr(arkleg_ingester, "session_scope", no_session)
    name = "ChamberActions.txt"
    size, _mod, body = fake_ftp.files[name]
    fake_ftp.files[name] = (size, "20270112130000", body)
    try:
        await arkleg_ingester.poll_once(full=False)
        assert arkleg_ingester._last_listing == arkleg_ingester._signature(
            arkleg_ftp.listing(fake_ftp, arkleg_ingester.FILES_TO_SYNC)
        )
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_failed_ingest_leaves_the_change_for_the_next_poll(fake_ftp, monkeypatch):
    monkeypatch.setenv("ARKLEG_FTP_PASSWORD", "x")
    monkeypatch.setenv("ARKLEG_FTP_TLS_SPKI_PIN", "x")
    from legtrack_platform.config import get_settings

    get_settings.cache_clear()
    arkleg_ingester._FILE_CACHE.update(arkleg_ingester._fetch_files(full=True)[3])
    monkeypatch.setattr(arkleg_ingester, "_last_listing", None)

    def broken_db():
        raise RuntimeError("database down")

    monkeypatch.setattr(arkleg_ingester, "session_scope", broken_db)
    fake_ftp.files["ChamberActions.txt"] = (999, "20270112140000", b"actions-v2")
    try:
        with pytest.raises(RuntimeError):
            await arkleg_ingester.poll_once(full=False)
        assert arkleg_ingester._last_listing is None
        _files, _sig, changed, _fetched = arkleg_ingester._fetch_files(full=False)
        assert changed
    finally:
        get_settings.cache_clear()
