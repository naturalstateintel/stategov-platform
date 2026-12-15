"""ArkLeg bill versions in shadow mode (workers/arkleg_versions and
workers/arkleg_versions_ingester).

No network: FTP listings are dicts of path -> MLSD entries, shaped like what
secureftp.arkleg.state.ar.us returned for these bills, and the PreviousVersions
pages are recorded fixtures. DB tests run on the rolled-back `db` session.
"""

from __future__ import annotations

import ftplib
import json
import uuid
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import text

from legtrack_platform.workers import arkleg_versions as av
from legtrack_platform.workers import arkleg_versions_ingester as ing
from legtrack_platform.workers import version_identity as vi

FIXTURES = Path(__file__).parent / "fixtures" / "version_identity"
S = "2025R"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text()


def f(size: str = "1000", modify: str = "20250116150500.000") -> dict[str, str]:
    return {"type": "file", "size": size, "modify": modify}


def d(modify: str = "20250401160000.000") -> dict[str, str]:
    return {"type": "dir", "modify": modify}


# The HB1150 folder as listed: Original (underscore), V2-V4 (no underscore),
# an .rtf beside each PDF. V2 was re-posted on 2025-03-12.
HB1150 = [
    ("HB1150_011620250903.pdf", f("2000", "20250116150359.000")),
    ("HB1150_011620250903.rtf", f("9000", "20250116150359.000")),
    ("HB1150021120250942.pdf", f("2100", "20250312140000.000")),
    ("HB1150021120250942.rtf", f("9100", "20250312140000.000")),
    ("HB1150031820251024.pdf", f("2200", "20250318152500.000")),
    ("HB1150040120250959.pdf", f("2300", "20250401150000.000")),
]


# ---------------------------------------------------------------------------
# Filenames and time
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stamp", "utc"),
    [
        # January: CST, UTC-6.
        ("011320251439", datetime(2025, 1, 13, 20, 39, tzinfo=UTC)),
        # July: CDT, UTC-5.
        ("070120251200", datetime(2025, 7, 1, 17, 0, tzinfo=UTC)),
        # Fall-back hour happens twice; the first (CDT) reading is used.
        ("110220250130", datetime(2025, 11, 2, 6, 30, tzinfo=UTC)),
        # Spring-forward gap never happened on a Central clock: rejected.
        ("030920250230", None),
        ("030920250330", datetime(2025, 3, 9, 8, 30, tzinfo=UTC)),
        ("023020251200", None),
        ("0113202514", None),
        ("01132025143x", None),
    ],
)
def test_central_stamp_to_utc(stamp, utc) -> None:
    assert av.central_stamp_to_utc(stamp) == utc


def test_central_date_uses_arkansas_day() -> None:
    # 03:00 UTC on Jan 14 is still Jan 13 in Little Rock.
    assert av.central_date(datetime(2025, 1, 14, 3, 0, tzinfo=UTC)) == date(2025, 1, 13)


def test_parse_folder_underscore_original_and_no_underscore_amendments() -> None:
    p = av.parse_folder(S, "HB1150", list(reversed(HB1150)))
    assert p.anomaly is None
    assert [(v.sequence, v.label, v.filename) for v in p.versions] == [
        (1, "Draft", "HB1150_011620250903.pdf"),
        (2, "V2", "HB1150021120250942.pdf"),
        (3, "V3", "HB1150031820251024.pdf"),
        (4, "V4", "HB1150040120250959.pdf"),
    ]
    first, second = p.versions[0], p.versions[1]
    assert first.filed_at == datetime(2025, 1, 16, 15, 3, tzinfo=UTC)
    assert first.filed_date == date(2025, 1, 16)
    assert first.source_key == "/Bills/2025R/Public/HB1150/HB1150_011620250903.pdf"
    assert first.pdf_url == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
        "?path=%2FBills%2F2025R%2FPublic%2FHB1150%2FHB1150_011620250903.pdf"
    )
    assert first.file_size == 2000
    # The re-posted V2 keeps its filing stamp; the file time is kept apart.
    assert second.filed_date == date(2025, 2, 11)
    assert second.file_modified_at == datetime(2025, 3, 12, 14, 0, tzinfo=UTC)


def test_parse_folder_ignores_rtf_and_dirs() -> None:
    entries = [
        ("HB1001_011320251439.pdf", f()),
        ("HB1001_011320251439.rtf", f()),
        ("HB1001011520250942.RTF", f()),
        ("Old", d()),
    ]
    p = av.parse_folder(S, "HB1001", entries)
    assert [v.label for v in p.versions] == ["Draft"]


@pytest.mark.parametrize(
    ("entries", "anomaly"),
    [
        ([("HB1001.pdf", f())], "unparsed file HB1001.pdf"),
        ([("HB1001_023020251439.pdf", f())], "unparsed file HB1001_023020251439.pdf"),
        ([("HB1001_011320251439.rtf", f())], "no versions"),
        # A nonexistent Central time (spring-forward gap) is not guessed at.
        ([("HB1001_030920250230.pdf", f())], "unparsed file HB1001_030920250230.pdf"),
        ([("HB1001011320251439.pdf", f())], "0 originals"),
        (
            [("HB1001_011320251439.pdf", f()), ("HB1001_011420251439.pdf", f())],
            "2 originals",
        ),
        (
            [("HB1001_011320251439.pdf", f()), ("HB1001011220251439.pdf", f())],
            "original HB1001_011320251439.pdf is not the oldest file",
        ),
    ],
)
def test_parse_folder_anomalies_hide_the_whole_folder(entries, anomaly) -> None:
    p = av.parse_folder(S, "HB1001", entries)
    assert p.versions == []
    assert p.anomaly == anomaly


def test_bill_folders_ignore_mutable_current_pdf_and_other_dirs() -> None:
    parent = [
        ("HB1150", d("20250401160000")),
        ("HB1150.pdf", f()),
        ("HB1150.rtf", f()),
        ("Searchable", d()),
        ("sb1", d("20250102030405")),
    ]
    assert av.bill_folders(parent) == {
        "HB1150": datetime(2025, 4, 1, 16, 0, tzinfo=UTC),
        "SB1": datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC),
    }


def test_mlsd_facts() -> None:
    assert av.mlsd_time("20250113203905.123") == datetime(
        2025, 1, 13, 20, 39, 5, 123000, tzinfo=UTC
    )
    assert av.mlsd_time("garbage") is None
    assert av.mlsd_size("123") == 123
    assert av.mlsd_size(None) is None


def test_listing_fingerprint_is_order_free_and_sees_reposts() -> None:
    a = av.listing_fingerprint(HB1150)
    assert a == av.listing_fingerprint(list(reversed(HB1150)))
    reposted = [
        (n, f(x["size"], "20260101000000.000") if n.startswith("HB1150_") else x) for n, x in HB1150
    ]
    assert av.listing_fingerprint(reposted) != a
    assert av.listing_fingerprint(HB1150[:-1]) != a


# ---------------------------------------------------------------------------
# Acts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("descriptions", "n"),
    [
        (["Notification that HB1150 is now Act 624"], 624),
        (["Read the third time", "notification that SB2 IS NOW ACT 3"], 3),
        (["Notification that HB1150 is now Act 624", "Act 624 printed"], 624),
        (["Notification that HB1 is now Act 1", "Notification that HB1 is now Act 2"], None),
        (["Referred to committee", None], None),
        ([], None),
    ],
)
def test_act_number(descriptions, n) -> None:
    assert av.act_number(descriptions) == n


def test_act_files_and_keys() -> None:
    files = av.act_files([("ACT624.pdf", f()), ("ACT624.rtf", f()), ("624.pdf", f()), ("Old", d())])
    assert list(files) == [624]
    assert av.act_source_key(S, 624) == "/ACTS/2025R/Public/ACT624.pdf"


# ---------------------------------------------------------------------------
# PreviousVersions pages (recorded)
# ---------------------------------------------------------------------------


def test_previous_versions_none() -> None:
    assert vi.previous_versions(_page("sb1-2025r-previous.html"), "SB1", S) == []


def test_previous_versions_original_only() -> None:
    page = _page("hb1029-2025r-previous.html")
    v2 = "%2FBills%2F2025R%2FPublic%2FHB1029%2FHB1029011620251503.pdf"
    start = page.index(v2)
    page = page[: page.rindex("<a", 0, start)] + page[page.index("</a>", start) + 4 :]
    assert vi.previous_versions(page, "HB1029", S) == [
        ("Original", "/Bills/2025R/Public/HB1029/HB1029_112020241451.pdf")
    ]


def test_previous_versions_original_and_amendments() -> None:
    assert vi.previous_versions(_page("hb1150-2025r-previous.html"), "HB1150", S) == [
        ("Original", "/Bills/2025R/Public/HB1150/HB1150_011620250903.pdf"),
        ("V2", "/Bills/2025R/Public/HB1150/HB1150021120250942.pdf"),
        ("V3", "/Bills/2025R/Public/HB1150/HB1150031820251024.pdf"),
        ("V4", "/Bills/2025R/Public/HB1150/HB1150040120250959.pdf"),
    ]


def test_previous_versions_rejects_foreign_links() -> None:
    page = _page("hb1029-2025r-previous.html")
    foreign = page.replace(
        'href="/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1029%2F',
        'href="https://arkleg.example.com/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1029%2F',
    )
    assert foreign != page
    # Every version anchor now points off-site: nothing vouched for.
    assert vi.previous_versions(foreign, "HB1029", S) is None
    # One foreign anchor among real ones is skipped, not followed.
    one = page.replace(
        'href="/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1029%2FHB1029011620251503.pdf"',
        'href="https://evil.example/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1029%2FHB1029011620251503.pdf"',
    )
    assert vi.previous_versions(one, "HB1029", S) == [
        ("Original", "/Bills/2025R/Public/HB1029/HB1029_112020241451.pdf")
    ]
    # Another bill's page is not this bill's.
    assert vi.previous_versions(page, "HB1150", S) is None


def test_crosscheck() -> None:
    listed = vi.previous_versions(_page("hb1150-2025r-previous.html"), "HB1150", S)
    ours = [(v.sequence, v.source_key) for v in av.parse_folder(S, "HB1150", HB1150).versions]
    assert av.crosscheck(ours, listed) == ("agree", None)
    status, note = av.crosscheck(ours[:-1], listed)
    assert status == "disagree"
    assert note == "V4: folder=- page=HB1150040120250959.pdf"
    assert av.crosscheck(ours, []) == ("disagree", "page lists no versions; folder has 4")
    assert av.crosscheck(ours, None) == ("error", "page not recognized")


# ---------------------------------------------------------------------------
# Diff report classification
# ---------------------------------------------------------------------------


def _l(bill, doc, label, url, filed=None, status=None, resolved=None):
    return av.LegiscanRow(S, bill, doc, label, url, filed, status, resolved)


def _s(bill, key, kind="bill", seq=None, label="Draft", filed=None):
    return av.ShadowRow(S, bill, key, kind, seq, label, filed)


MUTABLE_URL = "https://arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2F{}.pdf"
ACT_URL = (
    "https://arkleg.state.ar.us/Acts/FTPDocument?path=%2FACTS%2F2025R%2FPublic%2F"
    "&file={}.pdf&ddBienniumSession=2025%2F2025R"
)


def test_official_path_forms() -> None:
    assert av._official_path(ACT_URL.format(624)) == "/ACTS/2025R/Public/ACT624.pdf"
    assert (
        av._official_path(vi.archive_url("/Bills/2025R/Public/HB1/HB1_011320251439.pdf"))
        == "/Bills/2025R/Public/HB1/HB1_011320251439.pdf"
    )
    assert av._official_path(MUTABLE_URL.format("HB1")) is None
    assert av._official_path("https://legiscan.com/AR/text/HB1/2025") is None


def test_compare_buckets() -> None:
    hb1150 = "/Bills/2025R/Public/HB1150/"
    legiscan = [
        # resolved to the archive file -> matched by resolved_url
        _l(
            "HB1150",
            1,
            "Draft",
            MUTABLE_URL.format("HB1150"),
            date(2025, 1, 16),
            "verified",
            vi.archive_url(hb1150 + "HB1150_011620250903.pdf"),
        ),
        # Act link -> matched to the act row; dates differ
        _l("HB1150", 2, "Chaptered", ACT_URL.format(624), date(2025, 4, 21)),
        # mutable Draft link only -> stands for the Original
        _l("HB1001", 3, "Draft", MUTABLE_URL.format("HB1001"), date(2025, 1, 13)),
        # a second Draft for the same Original -> duplicate
        _l("HB1001", 4, "Draft", MUTABLE_URL.format("HB1001"), date(2025, 1, 13)),
        # no ArkLeg folder at all
        _l("SB9", 5, "Draft", MUTABLE_URL.format("SB9")),
        # an act the archive does not have
        _l("HB1001", 6, "Chaptered", ACT_URL.format(7)),
        # nothing to map
        _l("HB1001", 7, "Engrossed", "https://legiscan.com/x"),
    ]
    shadow = [
        _s("HB1150", hb1150 + "HB1150_011620250903.pdf", seq=1, filed=date(2025, 1, 16)),
        _s("HB1150", hb1150 + "HB1150021120250942.pdf", seq=2, label="V2"),
        _s(
            "HB1150",
            "/ACTS/2025R/Public/ACT624.pdf",
            kind="act",
            label="Chaptered",
            filed=date(2025, 4, 16),
        ),
        _s(
            "HB1001",
            "/Bills/2025R/Public/HB1001/HB1001_011320251439.pdf",
            seq=1,
            filed=date(2025, 1, 13),
        ),
        _s("HB2", "/Bills/2025R/Public/HB2/HB2_011320251439.pdf", seq=1),
        _s("HB3", "/ACTS/2025R/Public/ACT9.pdf", kind="act", label="Chaptered"),
    ]
    r = av.compare(legiscan, shadow, samples=2).as_dict()
    assert r["bills"] == 5
    assert (r["legiscan_rows"], r["shadow_rows"]) == (7, 6)
    assert r["matched"] == {"resolved_url": 1, "act_url": 1, "mutable_original": 1}
    assert r["legiscan_only"] == {
        "duplicate": 1,
        "bill_not_in_arkleg": 1,
        "version_not_in_arkleg": 1,
        "unmappable": 1,
    }
    assert r["arkleg_only"] == {"amended": 1, "original": 1, "chaptered": 1}
    assert r["date_mismatch"] == 1
    assert r["samples"]["date_mismatch"][0]["arkleg_date"] == "2025-04-16"
    assert r["by_session"][S] == {"matched": 3, "legiscan_only": 4, "arkleg_only": 3}
    lines = av.report_lines(av.compare(legiscan, shadow))
    assert lines[0].startswith("bills compared: 5")


# ---------------------------------------------------------------------------
# FTP lister (fake FTP, no network)
# ---------------------------------------------------------------------------


class FakeFtp:
    def __init__(self, tree, fail: dict[str, int] | None = None):
        self.tree = tree
        self.fail = dict(fail or {})

    def mlsd(self, path, facts=None):
        if self.fail.get(path, 0) > 0:
            self.fail[path] -= 1
            raise ftplib.error_temp("421 timeout")
        if path not in self.tree:
            raise ftplib.error_perm("550 not found")
        return [(".", {"type": "cdir"}), *self.tree[path]]


class _Cm:
    def __init__(self, ftp):
        self.ftp = ftp

    def __enter__(self):
        return self.ftp

    def __exit__(self, *a):
        return False


def _lister(ftp, **kw) -> ing.FtpLister:
    return ing.FtpLister(lambda: _Cm(ftp), pause_s=0, sleep=lambda s: None, **kw)


def test_lister_550_is_none_and_one_retry() -> None:
    ftp = FakeFtp({"/a": [("x.pdf", f())]}, fail={"/a": 1})
    with _lister(ftp) as lister:
        assert lister.list("/missing") is None
        assert lister.list("/a") == [("x.pdf", f())]
        assert lister.listings == 3


def test_lister_gives_up_on_one_path_then_on_the_archive() -> None:
    ftp = FakeFtp({}, fail={"/a": 99, "/b": 99})
    lister = _lister(ftp, max_failures=4)
    with pytest.raises(ing.ListingFailedError):
        lister.list("/a")
    with pytest.raises(ing.ListingFailedError):
        lister.list("/b")
    with pytest.raises(ing.FtpUnavailableError):
        lister.list("/c")


# ---------------------------------------------------------------------------
# DB: upsert idempotence, fingerprint skip, cross-check
# ---------------------------------------------------------------------------


# DB tests use a session code no other test commits, so a committed AR 2025R
# row elsewhere in the shared test database cannot collide with the seed.
DB_S = "2091R"


def _db_page() -> str:
    """The recorded HB1150 page, moved to DB_S."""
    return _page("hb1150-2025r-previous.html").replace("2025R", DB_S).replace("2025%2F", "2091%2F")


class FakeLister:
    def __init__(self, tree):
        self.tree = tree
        self.listings = 0
        self.paths: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def list(self, path):
        self.listings += 1
        self.paths.append(path)
        return self.tree.get(path)


def _tree(hb1150=HB1150) -> dict[str, list]:
    return {
        f"/BILLS/{DB_S}/Public": [
            ("HB1150", d("20250401160000")),
            ("HB1150.pdf", f()),
            ("HB1001", d()),  # not in this test's DB
            ("Searchable", d()),
        ],
        f"/BILLS/{DB_S}/Public/HB1150": hb1150,
        f"/ACTS/{DB_S}/Public": [("ACT624.pdf", f("5000", "20250417130000"))],
    }


def _route_session_scope(monkeypatch, db) -> None:
    class _Scope:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            await db.flush()
            return False

    monkeypatch.setattr(ing, "session_scope", lambda: _Scope())


async def _seed(db) -> uuid.UUID:
    sid, bid = uuid.uuid4(), uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
            "VALUES (:id, 'AR', '2091R', 2091, 'regular', 'Versions Test Session')"
        ),
        {"id": sid},
    )
    await db.execute(
        text(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, "
            "last_action_date) VALUES (:id, :sid, 'HB1150', 'H', 'B', 1150, 'Test bill', "
            "'2025-04-16')"
        ),
        {"id": bid, "sid": sid},
    )
    await db.execute(
        text(
            "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_description, sequence) "
            "VALUES (:id, :bid, '2025-04-16 15:00+00', 'H', 'Notification that HB1150 is now Act 624', 1)"
        ),
        {"id": uuid.uuid4(), "bid": bid},
    )
    await db.execute(
        text(
            "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, filed_date, pdf_url) "
            "VALUES (:id, :bid, 3100001, 'Draft', '2025-01-16', :url)"
        ),
        {
            "id": uuid.uuid4(),
            "bid": bid,
            "url": MUTABLE_URL.replace("2025R", DB_S).format("HB1150"),
        },
    )
    return bid


async def _shadow(db, bid):
    return (
        await db.execute(
            text(
                "SELECT id, source_key, kind, sequence, version_label, filed_date, first_seen_at, "
                "last_seen_at, listed FROM bill_versions_shadow WHERE bill_id = :b "
                "ORDER BY kind, sequence, source_key"
            ),
            {"b": bid},
        )
    ).all()


def _http(page: str, seen: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if str(request.url) == vi.listing_url("HB1150", DB_S):
            return httpx.Response(200, text=page)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_run_pass_is_idempotent_and_skips_unchanged_folders(db, monkeypatch) -> None:
    _route_session_scope(monkeypatch, db)
    bid = await _seed(db)
    tree = _tree()
    seen: list[str] = []
    t1 = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    t2 = t1 + timedelta(days=8)  # a week on: the full pass is due again

    async with _http(_db_page(), seen) as http:
        first = await ing.run_pass(
            mode=ing.FULL,
            sessions=[DB_S],
            lister_factory=lambda: FakeLister(tree),
            http=http,
            now=t1,
        )
        rows = await _shadow(db, bid)
        assert first["versions_inserted"] == 5
        assert first["crosscheck_agree"] == 1
        assert first["folder_not_in_db"] == 1
        assert [(r.kind, r.sequence, r.version_label) for r in rows] == [
            ("act", None, "Chaptered"),
            ("bill", 1, "Draft"),
            ("bill", 2, "V2"),
            ("bill", 3, "V3"),
            ("bill", 4, "V4"),
        ]
        act = rows[0]
        assert act.source_key == f"/ACTS/{DB_S}/Public/ACT624.pdf"
        assert act.filed_date == date(2025, 4, 16)
        assert {r.first_seen_at for r in rows} == {t1}

        # A full pass lists the folder again; its fingerprint matches, so
        # nothing is parsed, no row is added and ids and first_seen stay.
        second = await ing.run_pass(
            mode=ing.FULL,
            sessions=[DB_S],
            lister_factory=lambda: FakeLister(tree),
            http=http,
            now=t2,
        )
        again = await _shadow(db, bid)
        assert second.get("versions_inserted", 0) == 0
        assert second["folder_unchanged"] == 1
        assert [r.id for r in again] == [r.id for r in rows]
        assert {r.first_seen_at for r in again} == {t1}
        assert {r.last_seen_at for r in again} == {t2}
        # Already cross-checked since the last change: no second page fetch.
        assert len(seen) == 1

        # A changed-only pass does not even open a folder whose mtime held.
        lister = FakeLister(tree)
        third = await ing.run_pass(
            mode=ing.CHANGED, sessions=[DB_S], lister_factory=lambda: lister, http=http, now=t2
        )
        assert third["folder_not_moved"] == 1
        assert f"/BILLS/{DB_S}/Public/HB1150" not in lister.paths

    # A full re-parse of the same files is still a no-op on the rows.
    stats: Counter = Counter()
    plan = ing.SessionPlan(DB_S, bills={"HB1150": bid}, full=True)
    scan = ing.scan_sessions(FakeLister(tree), [plan], max_folders=10)[0]
    await ing.write_session(db, plan, scan, t2)
    stats.update(scan.stats)
    assert stats["versions_unchanged"] == 4
    assert len(await _shadow(db, bid)) == 5

    # LegiScan's row is untouched.
    legiscan = (
        await db.execute(
            text("SELECT doc_id, source, source_key FROM bill_versions WHERE bill_id = :b"),
            {"b": bid},
        )
    ).all()
    assert [tuple(r) for r in legiscan] == [(3100001, "legiscan", None)]


async def test_changed_listing_reparses_and_keeps_changed_at(db, monkeypatch) -> None:
    _route_session_scope(monkeypatch, db)
    bid = await _seed(db)
    t1 = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    t2 = t1 + timedelta(days=8)
    t3 = t2 + timedelta(hours=1)
    three = HB1150[:-1]
    await ing.run_pass(
        mode=ing.FULL,
        sessions=[DB_S],
        crosscheck=False,
        lister_factory=lambda: FakeLister(_tree(three)),
        now=t1,
    )
    # V4 lands. The folder's mtime did not move (as on ArkLeg for re-posts),
    # but a full pass lists it anyway and the fingerprint changes.
    stats = await ing.run_pass(
        mode=ing.FULL,
        sessions=[DB_S],
        crosscheck=False,
        lister_factory=lambda: FakeLister(_tree()),
        now=t2,
    )
    assert stats["versions_inserted"] == 1
    # A forced re-parse with no change must not move changed_at.
    await ing.run_pass(
        mode=ing.FULL,
        sessions=[DB_S],
        bills={"HB1150"},
        crosscheck=False,
        lister_factory=lambda: FakeLister(_tree()),
        now=t3,
    )
    folder = (
        await db.execute(
            text(
                "SELECT status, version_count, changed_at, checked_at FROM arkleg_version_folders "
                "WHERE session_code = '2091R' AND bill_number = 'HB1150'"
            )
        )
    ).one()
    assert (folder.status, folder.version_count) == ("ok", 4)
    assert (folder.changed_at, folder.checked_at) == (t2, t3)
    assert len(await _shadow(db, bid)) == 5


async def test_anomalous_folder_is_hidden_and_never_deletes(db, monkeypatch) -> None:
    _route_session_scope(monkeypatch, db)
    bid = await _seed(db)
    t1 = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    await ing.run_pass(
        mode=ing.FULL,
        sessions=[DB_S],
        crosscheck=False,
        lister_factory=lambda: FakeLister(_tree()),
        now=t1,
    )
    broken = [*HB1150, ("HB1150_050120250959.pdf", f())]
    stats = await ing.run_pass(
        mode=ing.FULL,
        sessions=[DB_S],
        crosscheck=False,
        lister_factory=lambda: FakeLister(_tree(broken)),
        now=t1 + timedelta(days=8),
    )
    assert stats["folder_anomaly"] == 1
    note = (
        await db.execute(
            text("SELECT status, note FROM arkleg_version_folders WHERE bill_id = :b"), {"b": bid}
        )
    ).one()
    assert tuple(note) == ("anomaly", "2 originals")
    assert len(await _shadow(db, bid)) == 5


async def test_crosscheck_disagreement_is_recorded(db, monkeypatch) -> None:
    _route_session_scope(monkeypatch, db)
    bid = await _seed(db)
    seen: list[str] = []
    page = _db_page().replace("HB1150 V4<", "HB1150 V5<")
    async with _http(page, seen) as http:
        stats = await ing.run_pass(
            mode=ing.FULL,
            sessions=[DB_S],
            lister_factory=lambda: FakeLister(_tree()),
            http=http,
            now=datetime(2026, 11, 24, 12, 0, tzinfo=UTC),
        )
    assert stats["crosscheck_disagree"] == 1
    row = (
        await db.execute(
            text(
                "SELECT crosscheck_status, crosscheck_note FROM arkleg_version_folders WHERE bill_id = :b"
            ),
            {"b": bid},
        )
    ).one()
    assert row.crosscheck_status == "disagree"
    assert "V5: folder=- page=HB1150040120250959.pdf" in row.crosscheck_note


async def test_report_compares_legiscan_with_shadow(db, monkeypatch) -> None:
    _route_session_scope(monkeypatch, db)
    await _seed(db)
    await ing.run_pass(
        mode=ing.FULL,
        sessions=[DB_S],
        crosscheck=False,
        lister_factory=lambda: FakeLister(_tree()),
        now=datetime(2026, 11, 24, 12, 0, tzinfo=UTC),
    )
    diff = await ing.report(sessions=[DB_S])
    assert diff["matched"] == {"mutable_original": 1}
    assert diff["arkleg_only"] == {"amended": 3, "chaptered": 1}
    assert diff["legiscan_only_total"] == 0
    assert diff["archive"]["folders_listed"] == 1
    assert diff["archive"]["reposted_files"] == 1  # V2, re-posted a month later


# ---------------------------------------------------------------------------
# Review round 1
# ---------------------------------------------------------------------------


class _RefusingFtp(FakeFtp):
    def mlsd(self, path, facts=None):
        if path == "/refused":
            raise ftplib.error_perm("501 not allowed")
        return super().mlsd(path, facts)


def test_lister_login_refusal_is_an_outage_not_a_missing_folder() -> None:
    attempts = 0

    def connect():
        nonlocal attempts
        attempts += 1
        raise ftplib.error_perm("550 login refused")

    lister = ing.FtpLister(connect, pause_s=0, sleep=lambda s: None, max_failures=3)
    with pytest.raises(ing.ListingFailedError):
        lister.list("/a")  # two connect attempts, not "folder missing"
    with pytest.raises(ing.FtpUnavailableError):
        lister.list("/b")
    assert attempts == 3


def test_lister_other_permanent_reply_fails_only_that_path() -> None:
    lister = _lister(_RefusingFtp({"/a": [("x.pdf", f())]}), max_failures=1)
    with pytest.raises(ing.ListingFailedError):
        lister.list("/refused")
    # Not counted as the archive failing: the next path still lists.
    assert lister.list("/a") == [("x.pdf", f())]


def test_scan_keeps_what_was_listed_when_the_archive_breaks() -> None:
    class Breaks(FakeLister):
        def list(self, path):
            if path.endswith("/SB1"):
                raise ValueError("garbled MLSD line")
            return super().list(path)

    tree = {
        "/BILLS/2025R/Public": [("HB1150", d()), ("SB1", d())],
        "/BILLS/2025R/Public/HB1150": HB1150,
    }
    plan = ing.SessionPlan(S, bills={"HB1150": uuid.uuid4(), "SB1": uuid.uuid4()}, full=True)
    [scan] = ing.scan_sessions(Breaks(tree), [plan], max_folders=10)
    assert [fs.bill_number for fs in scan.folders] == ["HB1150"]
    assert scan.folders[0].parse is not None
    assert scan.stats["ftp_unavailable"] == 1


def test_full_pass_lists_least_recently_listed_first() -> None:
    cut = datetime(2026, 11, 17, tzinfo=UTC)
    old = datetime(2026, 11, 1, tzinfo=UTC)
    older = datetime(2026, 10, 1, tzinfo=UTC)
    recent = datetime(2026, 11, 20, tzinfo=UTC)
    m = datetime(2025, 1, 1, tzinfo=UTC)
    bills = {b: uuid.uuid4() for b in ("HB1", "HB2", "HB3", "HB4")}
    plan = ing.SessionPlan(
        S,
        bills=bills,
        folders={
            "HB1": ing.FolderState(m, "x", recent),
            "HB2": ing.FolderState(m, "x", old),
            "HB4": ing.FolderState(m, "x", older),
        },
        full=True,
        full_before=cut,
    )
    stats: Counter = Counter()
    order = ing.select_folders(plan, dict.fromkeys(bills, m), stats)
    assert order == ["HB3", "HB4", "HB2"]  # never, then oldest; HB1 is not due
    assert stats["folder_recently_listed"] == 1


@pytest.fixture
def once_cli(monkeypatch):
    monkeypatch.setattr(ing.get_settings(), "arkleg_versions_enabled", True)
    monkeypatch.setattr(ing, "_ftp_ready", lambda: True)
    monkeypatch.setattr(ing, "configure_secure_logging", lambda **kw: None)
    monkeypatch.setattr(ing, "_last_success", AsyncMock(return_value=None))
    monkeypatch.setattr(ing, "run_pass", AsyncMock())
    monkeypatch.setattr(ing.heartbeat, "record", AsyncMock(return_value=True))


@pytest.mark.usefixtures("once_cli")
@pytest.mark.parametrize(
    ("days_since_full", "mode", "jobs"),
    [(8, ing.FULL, [ing.JOB, ing.JOB_FULL]), (1, ing.CHANGED, [ing.JOB])],
)
def test_once_runs_scheduled_pass(days_since_full, mode, jobs, capsys):
    ing._last_success.return_value = datetime.now(UTC) - timedelta(days=days_since_full)
    stats = {"mode": mode, "sessions": 2, "in_session": True}
    ing.run_pass.return_value = stats

    ing.main(["once"])

    assert json.loads(capsys.readouterr().out) == stats
    ing._last_success.assert_awaited_once_with(ing.JOB_FULL)
    ing.run_pass.assert_awaited_once_with(mode=mode)
    beats = ing.heartbeat.record.await_args_list
    assert [beat.args[0] for beat in beats] == jobs
    for beat in beats:
        assert beat.kwargs["status"] == "ok"
        assert beat.kwargs["stats"] == {"sessions": 2}
        assert beat.kwargs["next_due_at"] > beat.kwargs["finished_at"]


@pytest.mark.usefixtures("once_cli")
@pytest.mark.parametrize(
    ("flags", "overrides"),
    [
        (["--mode", "changed"], {"mode": ing.CHANGED}),
        (["--mode", "full"], {"mode": ing.FULL}),
        (["--session", S], {"sessions": [S]}),
        (["--bill", "HB1150"], {"bills": {"HB1150"}}),
        (["--no-crosscheck"], {"crosscheck": False}),
    ],
)
def test_once_overrides_skip_scheduling(flags, overrides, capsys):
    args = {"mode": ing.CHANGED, "sessions": None, "bills": None, "crosscheck": True} | overrides
    ing.run_pass.return_value = {"mode": args["mode"]}

    ing.main(["once", *flags])

    assert json.loads(capsys.readouterr().out) == ing.run_pass.return_value
    ing.run_pass.assert_awaited_once_with(**args)
    ing._last_success.assert_not_awaited()
    ing.heartbeat.record.assert_not_awaited()


@pytest.mark.usefixtures("once_cli")
def test_once_failed_pass_records_failure_and_exits_nonzero(capsys):
    ing.run_pass.side_effect = RuntimeError("pass failed")

    with pytest.raises(SystemExit) as exc:
        ing.main(["once"])

    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"mode": ing.FULL, "status": "failed"}
    ing.heartbeat.record.assert_awaited_once()
    beat = ing.heartbeat.record.await_args
    assert beat.args == (ing.JOB,)
    assert beat.kwargs["status"] == "failed"


@pytest.mark.usefixtures("once_cli")
def test_once_failed_schedule_lookup_exits_nonzero(capsys):
    ing._last_success.side_effect = RuntimeError("lookup failed")

    with pytest.raises(SystemExit) as exc:
        ing.main(["once"])

    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"status": "failed"}
    ing.run_pass.assert_not_awaited()
    ing.heartbeat.record.assert_not_awaited()


async def test_capped_full_pass_carries_on_and_only_then_counts_as_done(monkeypatch) -> None:
    beats: list[str] = []
    passes = iter([{"deferred": 7, "in_session": False}, {"in_session": False}])

    async def run_pass(mode):
        assert mode == ing.FULL
        return next(passes)

    async def last_success(job):
        return None

    async def record(job, **kw):
        beats.append(job)

    monkeypatch.setattr(ing, "run_pass", run_pass)
    monkeypatch.setattr(ing, "_last_success", last_success)
    monkeypatch.setattr(ing.heartbeat, "record", record)
    s = ing.get_settings()

    mode, _stats, wait = await ing.tick()
    assert (mode, beats) == (ing.FULL, [ing.JOB])
    assert wait == s.arkleg_versions_session_interval_s
    mode, _stats, wait = await ing.tick()
    assert beats == [ing.JOB, ing.JOB, ing.JOB_FULL]
    assert wait == s.arkleg_versions_interim_interval_s


async def test_removed_file_keeps_its_row_but_is_not_listed(db, monkeypatch) -> None:
    _route_session_scope(monkeypatch, db)
    bid = await _seed(db)
    t1 = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 24, 13, 0, tzinfo=UTC)
    t3 = t2 + timedelta(days=8)  # the folder is due for a full pass again
    seen: list[str] = []
    without_v3 = [e for e in HB1150 if not e[0].startswith("HB1150031820251024")]
    async with _http(_db_page(), seen) as http:
        await ing.run_pass(
            mode=ing.FULL,
            sessions=[DB_S],
            lister_factory=lambda: FakeLister(_tree()),
            http=http,
            now=t1,
        )
        stats = await ing.run_pass(
            mode=ing.FULL,
            sessions=[DB_S],
            bills={"HB1150"},
            lister_factory=lambda: FakeLister(_tree(without_v3)),
            http=http,
            now=t2,
        )
        assert stats["versions_unlisted"] == 1
        # Cross-checked against the folder as it is now (3 files, V4 moved
        # up to V3), not against the removed file's stale row.
        note = (
            await db.execute(
                text("SELECT crosscheck_note FROM arkleg_version_folders WHERE bill_id = :b"),
                {"b": bid},
            )
        ).scalar()
        assert "V4: folder=- page=HB1150040120250959.pdf" in note
        third = await ing.run_pass(
            mode=ing.FULL,
            sessions=[DB_S],
            crosscheck=False,
            lister_factory=lambda: FakeLister(_tree(without_v3)),
            now=t3,
        )
        assert third["folder_unchanged"] == 1
    rows = {r.source_key.rsplit("/", 1)[-1]: r for r in await _shadow(db, bid)}
    assert len(rows) == 5
    gone = rows["HB1150031820251024.pdf"]
    assert (gone.listed, gone.last_seen_at) == (False, t1)
    assert all(r.listed for k, r in rows.items() if k != "HB1150031820251024.pdf")
    report = await ing.report(sessions=[DB_S])
    assert report["shadow_rows"] == 4


async def test_failed_crosscheck_is_retried_with_backoff(db, monkeypatch) -> None:
    _route_session_scope(monkeypatch, db)
    bid = await _seed(db)
    t1 = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    statuses = [503]
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        code = statuses.pop(0) if statuses else 200
        return httpx.Response(code, text=_db_page() if code == 200 else "busy")

    async def folder():
        return (
            await db.execute(
                text(
                    "SELECT crosscheck_status, crosscheck_at, crosscheck_failures, "
                    "crosscheck_retry_at FROM arkleg_version_folders WHERE bill_id = :b"
                ),
                {"b": bid},
            )
        ).one()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:

        async def run(at):
            return await ing.run_pass(
                mode=ing.FULL,
                sessions=[DB_S],
                bills={"HB1150"},
                lister_factory=lambda: FakeLister(_tree()),
                http=http,
                now=at,
            )

        await run(t1)
        r = await folder()
        assert (r.crosscheck_status, r.crosscheck_at, r.crosscheck_failures) == ("error", None, 1)
        assert r.crosscheck_retry_at == t1 + timedelta(hours=1)
        await run(t1 + timedelta(minutes=30))  # before the retry time: no fetch
        assert len(seen) == 1
        later = t1 + timedelta(hours=2)
        await run(later)
        assert len(seen) == 2
        r = await folder()
        assert (r.crosscheck_status, r.crosscheck_at) == ("agree", later)
        assert (r.crosscheck_failures, r.crosscheck_retry_at) == (0, None)


def test_migration_sets_a_lock_timeout_before_touching_bill_versions(monkeypatch) -> None:
    import importlib.util
    from unittest.mock import MagicMock, call

    path = Path(__file__).parent.parent / "alembic" / "versions"
    spec = importlib.util.spec_from_file_location(
        "mig_arkleg_versions", path / "20261124_arkleg_versions_shadow.py"
    )
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    for step in (mig.upgrade, mig.downgrade):
        op = MagicMock()
        monkeypatch.setattr(mig, "op", op)
        step()
        assert op.mock_calls[0] == call.execute("SET LOCAL lock_timeout = '5s'")


class _BrokenLister(FakeLister):
    """Listing these paths fails every time (the lister gave up on them)."""

    def __init__(self, tree, broken):
        super().__init__(tree)
        self.broken = set(broken)

    def list(self, path):
        if path in self.broken:
            self.paths.append(path)
            raise ing.ListingFailedError(path)
        return super().list(path)


async def test_capped_pass_rotates_a_folder_that_keeps_failing(db, monkeypatch) -> None:
    _route_session_scope(monkeypatch, db)
    bid = await _seed(db)
    await db.execute(
        text(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "SELECT :id, session_id, 'SB1', 'S', 'B', 1, 'Second bill' FROM bills WHERE id = :b"
        ),
        {"id": uuid.uuid4(), "b": bid},
    )
    s = ing.get_settings().model_copy(update={"arkleg_versions_max_folders": 1})
    monkeypatch.setattr(ing, "get_settings", lambda: s)
    tree = _tree()
    tree[f"/BILLS/{DB_S}/Public"].append(("SB1", d()))
    tree[f"/BILLS/{DB_S}/Public/SB1"] = []
    hb, sb = (f"/BILLS/{DB_S}/Public/{b}" for b in ("HB1150", "SB1"))
    t1 = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    listed: list[list[str]] = []
    for i in range(3):
        lister = _BrokenLister(tree, [hb])
        stats = await ing.run_pass(
            mode=ing.FULL,
            sessions=[DB_S],
            crosscheck=False,
            lister_factory=lambda lister=lister: lister,
            now=t1 + timedelta(hours=i),
        )
        listed.append([p for p in lister.paths if p in (hb, sb)])
        assert stats.get("deferred", 0) == (1 if i < 2 else 0)
    # HB1150 fails first; SB1 gets its turn next pass; then HB1150 again.
    assert listed == [[hb], [sb], [hb]]
    folders = dict(
        (
            await db.execute(
                text(
                    "SELECT bill_number, checked_at FROM arkleg_version_folders "
                    "WHERE session_code = :s"
                ),
                {"s": DB_S},
            )
        ).all()
    )
    assert folders == {"HB1150": None, "SB1": t1 + timedelta(hours=1)}


async def test_vanished_bill_and_act_are_unlisted_only_after_a_good_listing(
    db, monkeypatch
) -> None:
    _route_session_scope(monkeypatch, db)
    bid = await _seed(db)
    t1 = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    parent, acts = f"/BILLS/{DB_S}/Public", f"/ACTS/{DB_S}/Public"

    async def run(lister, now):
        return await ing.run_pass(
            mode=ing.FULL,
            sessions=[DB_S],
            crosscheck=False,
            lister_factory=lambda: lister,
            now=now,
        )

    await run(FakeLister(_tree()), t1)
    before = await _shadow(db, bid)
    assert {r.kind for r in before} == {"bill", "act"}
    assert all(r.listed for r in before)

    # Listings fail: what was listed stays listed.
    stats = await run(_BrokenLister(_tree(), [parent, acts]), t1 + timedelta(days=8))
    assert stats["listing_failed"] == 1  # the session listing; acts not tried
    stats = await run(_BrokenLister(_tree(), [acts]), t1 + timedelta(days=16))
    assert stats["listing_failed"] == 1
    assert all(r.listed for r in await _shadow(db, bid))

    # Both listings read, HB1150 and its act gone: unlisted, never deleted.
    tree = _tree()
    tree[parent] = [e for e in tree[parent] if e[0] != "HB1150"]
    tree[acts] = []
    stats = await run(FakeLister(tree), t1 + timedelta(days=24))
    assert stats["versions_unlisted"] == len(before) - 1
    assert stats["acts_unlisted"] == 1
    after = await _shadow(db, bid)
    assert len(after) == len(before)
    assert not any(r.listed for r in after)
    folder = (
        await db.execute(
            text("SELECT status, listing_sha256 FROM arkleg_version_folders WHERE bill_id = :b"),
            {"b": bid},
        )
    ).one()
    assert tuple(folder) == ("missing", None)

    # It comes back: listed again.
    await run(FakeLister(_tree()), t1 + timedelta(days=25))
    assert all(r.listed for r in await _shadow(db, bid))


async def test_capped_pass_does_not_let_one_session_starve_another(db, monkeypatch) -> None:
    _route_session_scope(monkeypatch, db)
    await _seed(db)
    other, sid = "2092R", uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
            "VALUES (:id, 'AR', :c, 2092, 'regular', 'Versions Test Session 2')"
        ),
        {"id": sid, "c": other},
    )
    await db.execute(
        text(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES (:id, :sid, 'HB1', 'H', 'B', 1, 'Other session bill')"
        ),
        {"id": uuid.uuid4(), "sid": sid},
    )
    s = ing.get_settings().model_copy(update={"arkleg_versions_max_folders": 1})
    monkeypatch.setattr(ing, "get_settings", lambda: s)
    tree = _tree()
    tree[f"/BILLS/{other}/Public"] = [("HB1", d())]
    tree[f"/BILLS/{other}/Public/HB1"] = []
    hb, hb1 = f"/BILLS/{DB_S}/Public/HB1150", f"/BILLS/{other}/Public/HB1"
    t1 = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    listed: list[list[str]] = []
    for i in range(2):
        lister = _BrokenLister(tree, [hb])
        await ing.run_pass(
            mode=ing.FULL,
            sessions=[DB_S, other],
            crosscheck=False,
            lister_factory=lambda lister=lister: lister,
            now=t1 + timedelta(hours=i),
        )
        listed.append([p for p in lister.paths if p in (hb, hb1)])
    # The first session's failing folder goes behind the second's untried one.
    assert listed == [[hb], [hb1]]
