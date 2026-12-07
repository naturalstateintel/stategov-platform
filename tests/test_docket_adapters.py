"""Discovery adapters (plan 2.3): Thrillshare and SmartSites.

tests/fixtures/docket_adapters/thrillshare_live_listings.json.gz holds the
85 Thrillshare folder listings the ingester fetched for the five live school
boards on 2026-10-27 (from its HTTP cache, no new requests).
thrillshare_live_walks.json is what ``ingest.apptegy_files`` returned for
them before the walk moved into ``adapters.thrillshare``, with the order the
listings were requested in. The walk must keep both.

tests/fixtures/docket_adapters/smartsites/ holds twelve SmartSites board
pages from nine districts, fetched once on 2026-10-27 through the polite client
on Railway (pages.json lists them).

tests/fixtures/docket_adapters/dry_run/ holds two dry runs recorded on the
docket-ingester service on 2026-10-27 (``python -m
legtrack_platform.docket.adapters dry-run --record``): eight Thrillshare and
ten SmartSites boards from the registry, every response they got, and what
they listed. Replaying the responses must list the same documents.
"""

from __future__ import annotations

import gzip
import json
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

from legtrack_platform.docket import adapters, ingest
from legtrack_platform.docket.adapters import BodySource, DocRef, smartsites, thrillshare
from legtrack_platform.docket.adapters import __main__ as dry
from legtrack_platform.docket.collectors import apptegy
from legtrack_platform.docket.registry.schema import load_dir

FIX = Path(__file__).parent / "fixtures" / "docket_adapters"
REGISTRY = Path(ingest.__file__).parent / "registry"


def _listings() -> dict[str, dict]:
    return json.loads(gzip.decompress((FIX / "thrillshare_live_listings.json.gz").read_bytes()))


def _client(listings: dict[str, dict], pages: dict[str, str] | None = None):
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url in listings:
            return httpx.Response(200, json=listings[url])
        if pages and url in pages:
            return httpx.Response(200, text=pages[url], headers={"content-type": "text/html"})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), requested


# ---------------------------------------------------------------------------
# The walk the live boards use
# ---------------------------------------------------------------------------


async def test_walk_matches_the_frozen_output_for_live_boards(monkeypatch):
    monkeypatch.setattr(ingest, "APPTEGY_DELAY_SECONDS", 0)
    expected = json.loads((FIX / "thrillshare_live_walks.json").read_text())
    assert expected["from_year"] == ingest.APPTEGY_FROM_YEAR
    client, requested = _client(_listings())
    got = {}
    async with client:
        ctx = type("Ctx", (), {"client": client})()
        for slug, board in apptegy.BOARDS.items():
            for kind, roots in (
                ("agenda", board.agenda_folders),
                ("minutes", board.minutes_folders),
            ):
                files = await ingest.apptegy_files(ctx, board, roots)
                got[f"{slug}/{kind}"] = [[f.name, f.url, list(f.path)] for f in files]
    assert got == expected["walks"]
    assert requested == expected["requested"]


def test_registry_matches_the_live_board_settings():
    """The registry's Thrillshare sources and apptegy.BOARDS describe the same
    folders, so the adapter run from the registry reads what ingest reads."""
    sources = {
        b.slug: s
        for f in load_dir(REGISTRY).values()
        for b in f.bodies
        for s in b.sources
        if s.adapter == "thrillshare" and b.enabled
    }
    assert set(sources) == set(apptegy.BOARDS)
    for slug, board in apptegy.BOARDS.items():
        config = sources[slug].config
        assert config["section"] == board.section, slug
        assert tuple(config.get("agenda_folders") or ()) == board.agenda_folders, slug
        assert tuple(config.get("minutes_folders") or ()) == board.minutes_folders, slug
        assert config.get("skip") == board.skip, slug


async def test_adapter_lists_live_boards_from_the_registry():
    bodies = {
        b.slug: (b, s)
        for f in load_dir(REGISTRY).values()
        for b in f.bodies
        for s in b.sources
        if s.adapter == "thrillshare" and b.enabled
    }
    expected = json.loads((FIX / "thrillshare_live_walks.json").read_text())["walks"]
    adapter = adapters.get("thrillshare")
    client, _ = _client(_listings())
    async with client:
        for slug, (body, source) in bodies.items():
            refs = await adapter.list_documents(
                BodySource.of(body, source), date(2025, 1, 1), client
            )
            walked = {u for k in ("agenda", "minutes") for _, u, _ in expected[f"{slug}/{k}"]}
            assert refs and {r.url for r in refs} <= walked, slug
            assert len({r.external_key for r in refs}) == len(refs), slug
            assert all(r.fetch_url == r.url for r in refs)
            assert all(
                r.meeting_date_hint is None or r.meeting_date_hint >= date(2025, 1, 1) for r in refs
            )
            assert {r.role for r in refs} <= {"agenda", "minutes"}


async def test_adapter_reads_armorel_roles_keys_and_titles():
    reg = load_dir(REGISTRY)
    body, source = next(
        (b, s)
        for f in reg.values()
        for b in f.bodies
        for s in b.sources
        if b.slug == "armorel-school-board" and s.adapter == "thrillshare"
    )
    client, _ = _client(_listings())
    async with client:
        refs = await thrillshare.ThrillshareAdapter().list_documents(
            BodySource.of(body, source), date(2026, 9, 1), client
        )
    sept = [r for r in refs if r.meeting_date_hint == date(2026, 9, 1)]
    assert {r.role for r in sept} == {"agenda", "minutes"}
    for r in refs:
        assert r.external_key.startswith("thrillshare:")
        assert r.url.startswith("https://files-backend.assets.thrillshare.com/")
        assert r.title and r.title.split(" / ")[0]


# ---------------------------------------------------------------------------
# Finding a site's section and board folders
# ---------------------------------------------------------------------------


def test_section_from_page_needs_exactly_one_documents_section():
    page = (
        '"/api/v2/s/34137/directories","/api/v2/s/34138/menus","/api/v2/s/34139/documents",'
        '\\"documents\\":\\"https://thrillshare-cmsv2.services.thrillshare.com/api/v2/s/34139/documents\\"'
    )
    assert thrillshare.section_from_page(page) == 34139
    assert thrillshare.section_from_page(page + '"/api/v2/s/50000/documents"') is None
    assert thrillshare.section_from_page("<html>no data</html>") is None


@pytest.mark.parametrize(
    ("name", "path", "role"),
    [
        ("School Board Minutes", ("State Required Information",), "minutes"),
        (" School Board Meeting Minutes", ("State Required Information",), "minutes"),
        ("Board Minutes", (), "minutes"),
        ("School Board Meeting Agenda", ("District", "School Board"), "agenda"),
        ("Meetings & Minutes", ("Board of Education",), "minutes"),
        ("Board Meeting Dates and Minutes", ("State Required Information",), "minutes"),
        ("Board Agendas and Minutes", (), "mixed"),
        ("Minutes of Regular and Special Meetings of the School Board", (), "minutes"),
        ("Minutes", ("State Required Information",), None),
        ("Certified PPC Meeting Minutes", ("Board",), None),
        ("Wellness Committee Minutes", ("School Board",), None),
        ("School Board Policies", (), None),
        ("Athletics", (), None),
    ],
)
def test_folder_role(name, path, role):
    assert thrillshare.folder_role(name, path) == role


def test_file_role_lets_a_specific_file_name_win():
    assert thrillshare.file_role("Agenda 9-1-25", "minutes") == "agenda"
    assert thrillshare.file_role("9-1-25", "minutes") == "minutes"
    assert thrillshare.file_role("Regular Meeting 9-1-25", "mixed") is None
    assert thrillshare.file_role("Minutes 9-1-25", "mixed") == "minutes"


def _folder(fid: int, name: str, files: list[str] = (), subs: list[tuple[int, str]] = ()) -> dict:
    return {
        "documents": [
            {
                "file_name": f,
                "file_extension": "pdf",
                "url": f"https://files-backend.assets.thrillshare.com/documents/asset/uploaded_file/1/x/"
                f"0000{fid:04d}-0000-4000-8000-{i:012d}/{f}.pdf?disposition=inline",
            }
            for i, f in enumerate(files)
        ],
        "items": [],
        "meta": {
            "folders": [{"id": i, "folder_name": n, "asset_count": 1} for i, n in subs],
            "links": {},
        },
    }


SITE = {
    thrillshare.root_url(7): _folder(
        0, "", subs=[(1, "State Required Information"), (2, "Athletics"), (3, "News")]
    ),
    apptegy.folder_url(7, 1): _folder(
        1,
        "State Required Information",
        subs=[
            (10, "School Board Minutes"),
            (11, "PPC Meeting Minutes"),
            (12, "2019-2020 Board Agendas"),
            (13, "Board Agendas"),
            (14, "2025-26 State Required Information"),
            (15, "Budget"),
        ],
    ),
    apptegy.folder_url(7, 14): _folder(14, "2025-26", subs=[(140, "Board Agendas and Minutes")]),
    apptegy.folder_url(7, 10): _folder(10, "School Board Minutes", subs=[(100, "2025-2026")]),
    apptegy.folder_url(7, 100): _folder(
        100, "2025-2026", files=["Minutes 10-13-2025", "Agenda 10-13-2025", "9-8-25"]
    ),
    apptegy.folder_url(7, 13): _folder(13, "Board Agendas", files=["October 13, 2025"]),
    apptegy.folder_url(7, 140): _folder(
        140, "Board Agendas and Minutes", files=["Minutes 11-10-2025", "Calendar 2025-26"]
    ),
}


async def test_find_board_folders_searches_toward_the_board():
    client, requested = _client(SITE)
    async with client:
        found = await thrillshare.find_board_folders(client, 7, from_year=2025)
    assert found.minutes_folders == (10,)
    assert found.agenda_folders == (13,)
    assert found.mixed_folders == (140,)
    assert found.config() == {
        "section": 7,
        "agenda_folders": [13],
        "minutes_folders": [10],
        "mixed_folders": [140],
    }
    # Root, State Required Information and the 2025-26 folder; never Athletics,
    # News, Budget or the PPC folder.
    assert requested == [
        thrillshare.root_url(7),
        apptegy.folder_url(7, 1),
        apptegy.folder_url(7, 14),
    ]
    assert found.listings == 3


async def test_find_board_folders_stops_at_the_budget():
    client, requested = _client(SITE)
    async with client:
        found = await thrillshare.find_board_folders(client, 7, from_year=2025, budget=1)
    assert len(requested) == 1 and found.listings == 1
    assert found.minutes_folders == ()


async def test_adapter_finds_section_and_folders_when_the_registry_has_none():
    page = "https://example7ar.sites.thrillshare.com/page/school-board"
    client, requested = _client(SITE, {page: '"/api/v2/s/7/documents"'})
    src = BodySource(body="example-school-board", key="thrillshare", url=page)
    adapter = thrillshare.ThrillshareAdapter()
    async with client:
        refs = await adapter.list_documents(src, date(2025, 7, 1), client)
    assert requested[0] == page
    assert adapter.found and adapter.found.config()["section"] == 7
    got = sorted((r.role, r.title) for r in refs)
    assert got == [
        ("agenda", "2025-2026 / Agenda 10-13-2025"),
        ("agenda", "October 13, 2025"),
        ("minutes", "2025-2026 / 9-8-25"),
        ("minutes", "2025-2026 / Minutes 10-13-2025"),
        ("minutes", "Minutes 11-10-2025"),
    ]


async def test_adapter_refuses_a_page_without_one_section():
    page = "https://example8ar.sites.thrillshare.com/page/school-board"
    client, _ = _client({}, {page: "<html></html>"})
    async with client:
        with pytest.raises(LookupError):
            await thrillshare.ThrillshareAdapter().list_documents(
                BodySource(body="x-school-board", key="thrillshare", url=page), None, client
            )


def test_docref_refuses_an_unknown_role():
    with pytest.raises(ValueError):
        DocRef(
            url="https://a.example/x.pdf",
            fetch_url="https://a.example/x.pdf",
            role="flyer",
            external_key="x",
        )


def test_registry_lists_the_adapters():
    assert adapters.get("thrillshare").key == "thrillshare"
    assert adapters.get("smartsites").key == "smartsites"
    with pytest.raises(KeyError):
        adapters.get("nope")


# ---------------------------------------------------------------------------
# SmartSites
# ---------------------------------------------------------------------------

SS = FIX / "smartsites"
MOUNT_IDA = "https://www.mountidaschools.com/school-board-information"
FORREST_CITY = "https://www.mustang.grsc.k12.ar.us/board-meeting-minutes"
FOUKE = "https://www.foukepanthers.org/56002_1"
BISMARCK_AGENDAS = "https://www.bismarcklions.net/222305_2"
BISMARCK_MINUTES = "https://www.bismarcklions.net/school-board-meetings"
ALPENA = "https://www.alpenaschools.k12.ar.us/regular-and-special-board-meeting-m"
GLEN_ROSE = "https://www.grbeavers.org/79348_2"
CAMDEN_FAIRVIEW = "https://cfsd.k12.ar.us/board-meeting-agendas"


def _ss_pages() -> dict[str, str]:
    manifest = json.loads((SS / "pages.json").read_text())
    return {
        url: gzip.decompress((SS / m["file"]).read_bytes()).decode("utf-8", "replace")
        for url, m in manifest.items()
    }


async def _ss_refs(url: str, since: date | None = None, **config) -> list[DocRef]:
    client, _ = _client({}, _ss_pages())
    async with client:
        return await adapters.get("smartsites").list_documents(
            BodySource(body="x-school-board", key="smartsites", url=url, config=config),
            since,
            client,
        )


def _roles(refs: list[DocRef]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in refs:
        out[r.role] = out.get(r.role, 0) + 1
    return out


@pytest.mark.parametrize(
    ("url", "every", "recent"),
    [
        (MOUNT_IDA, {"agenda": 21, "minutes": 117}, {"agenda": 21, "minutes": 20}),
        (CAMDEN_FAIRVIEW, {"agenda": 23}, {"agenda": 23}),
        (FORREST_CITY, {"minutes": 118}, {"minutes": 26}),
        (FOUKE, {"agenda": 58, "minutes": 60}, {"agenda": 25, "minutes": 29}),
        (
            "https://www.mansfieldtigers.org/board-minutes-of-regular-special-bo",
            {"minutes": 179},
            {"minutes": 24},
        ),
        ("https://www.mansfieldtigers.org/board-agenda", {}, {}),
        (BISMARCK_AGENDAS, {"agenda": 15}, {"agenda": 15}),
        (BISMARCK_MINUTES, {"minutes": 24}, {"minutes": 14}),
        ("https://magnetcove.k12.ar.us/140436_2", {"agenda": 42}, {"agenda": 17}),
        ("https://magnetcove.k12.ar.us/140437_2", {"minutes": 63}, {"minutes": 16}),
        (ALPENA, {"minutes": 136}, {"minutes": 6}),
        (GLEN_ROSE, {"agenda": 18, "minutes": 221}, {"agenda": 18, "minutes": 17}),
    ],
)
async def test_smartsites_lists_board_documents(url, every, recent):
    """What each recorded page lists on its own (``pages=[]`` turns off
    following), in full and since 2025-07-01. A change here means the adapter
    reads real pages differently; bump its version."""
    refs = await _ss_refs(url, pages=[])
    assert _roles(refs) == every
    assert len({r.external_key for r in refs}) == len(refs)
    assert all(r.external_key.startswith("smartsites:") and r.fetch_url == r.url for r in refs)
    assert all(r.title for r in refs)
    assert _roles(await _ss_refs(url, date(2025, 7, 1), pages=[])) == recent


@pytest.mark.parametrize(
    ("url", "other"),
    [
        (BISMARCK_AGENDAS, BISMARCK_MINUTES),
        (BISMARCK_MINUTES, BISMARCK_AGENDAS),
        ("https://magnetcove.k12.ar.us/140436_2", "https://magnetcove.k12.ar.us/140437_2"),
        (
            "https://www.mansfieldtigers.org/board-agenda",
            "https://www.mansfieldtigers.org/board-minutes-of-regular-special-bo",
        ),
    ],
)
async def test_smartsites_follows_the_boards_other_pages(url, other):
    """A source page's links to the board's other pages are read too (the
    recorded pages of the same site answer; the rest are 404 and skipped),
    and ``found`` names the followed pages that held documents."""
    adapter = smartsites.SmartSitesAdapter()
    client, _ = _client({}, _ss_pages())
    async with client:
        src = BodySource(body="x-school-board", key="smartsites", url=url)
        refs = await adapter.list_documents(src, None, client)
    alone = [*(await _ss_refs(url, pages=[])), *(await _ss_refs(other, pages=[]))]
    assert {r.external_key for r in refs} == {r.external_key for r in alone}
    assert adapter.found is not None
    assert adapter.found.pages == (other,)
    assert adapter.found.config() == {"pages": [{"url": other}]}


def test_smartsites_board_pages_skip_other_bodies_files_and_old_years():
    page = """
      <a href="/2026-2027-board">2026-2027 School Board Agendas and Minutes</a>
      <a href="/2023-2024-board">2023-2024 School Board Agendas and Minutes</a>
      <a href="https://www.district.example/board-minutes/">Board Minutes</a>
      <a href="https://district.example/board-minutes">Board Minutes</a>
      <a href="/wellness">Wellness Committee Minutes</a>
      <a href="/board">Board of Education</a>
      <a href="https://other.example/minutes">Minutes</a>
      <a href="https://files.smartsites.parentsquare.com/1/minutes.pdf">Minutes</a>
      <a href="/this-page">Board Agendas</a>
    """
    got = smartsites.board_pages(page, "https://www.district.example/this-page", date(2025, 10, 27))
    assert got == [
        "https://www.district.example/2026-2027-board",
        "https://www.district.example/board-minutes/",
    ]


def test_smartsites_reads_a_file_named_for_both_as_minutes():
    link = smartsites.Link(
        url="https://files.smartsites.parentsquare.com/6066/2025_july_agenda_and_board_minutes.pdf",
        site="6066",
        title="2025 July Board Meeting",
        row="2025 July Board Meeting",
        context=("2025-2026 School Board Agendas and Board Minutes",),
    )
    assert smartsites.role_of(link, None) == "minutes"
    # Labels over the link that name both do not decide.
    plain = smartsites.Link(
        url="https://files.smartsites.parentsquare.com/6066/september_8_2025_meeting.pdf",
        site="6066",
        title="2025 September Regular Board Meeting",
        row="",
        context=("2025-2026 School Board Agendas and Board Minutes",),
    )
    assert smartsites.role_of(plain, None) is None


async def test_smartsites_leaves_out_documents_that_are_not_the_boards():
    titles = {r.title for u in (FOUKE, BISMARCK_AGENDAS, GLEN_ROSE) for r in await _ss_refs(u)}
    for t in (
        "Child Find",
        "District Handbook",
        "2026-27 Calendar",
        "2026 Bismarck Football Schedule",
        "2026 - 2027 Board Meeting Schedule",
        "2026 - 2027 Board Handbook",
    ):
        assert t not in titles


async def test_smartsites_reads_the_document_component_label():
    refs = await _ss_refs(ALPENA)
    first = refs[0]
    assert first.title == "August 31, 2026 Regular Board Meeting Minutes"
    assert first.meeting_date_hint == date(2026, 8, 31)
    assert first.posted_at == datetime(2026, 9, 1)
    assert all(r.posted_at for r in refs)


async def test_smartsites_titles_a_generic_link_by_its_row():
    refs = await _ss_refs(FORREST_CITY)
    july = next(r for r in refs if r.meeting_date_hint == date(2026, 7, 16))
    assert july.title.startswith("July 16, 2026 July Regular Meeting")
    assert all(r.url.endswith((".pdf", ".docx", ".doc")) for r in refs)


async def test_smartsites_takes_the_role_from_the_file_name_in_a_table_of_months():
    """Mount Ida lays a year out as a table: one cell per month, an agenda
    link and a minutes link titled only by the month."""
    refs = {r.url.rsplit("/", 1)[-1]: r for r in await _ss_refs(MOUNT_IDA)}
    assert refs["special_board_minutes-august_3-2026.pdf"].role == "minutes"
    assert refs["special_board_agenda-august_3_2026.pdf"].role == "agenda"
    assert refs["aug_11_-_2025_-_brd_mtg_min.pdf"].role == "minutes"
    # "July 7" with a file name that says neither stays out.
    assert not any(k.startswith("july_7_2025_spec_brd_mtg") for k in refs)


async def test_smartsites_dates_a_day_by_the_school_year_over_it():
    refs = await _ss_refs(BISMARCK_AGENDAS)
    assert {r.title: r.meeting_date_hint for r in refs}["SEPTEMBER 15th"] == date(2026, 9, 15)


async def test_smartsites_keys_older_uploads_by_their_s3_path():
    keys = {r.external_key for r in await _ss_refs(GLEN_ROSE)}
    assert "smartsites:scschoolfiles/5017/signed_board_meeting_minutes_6-17-2024.pdf" in keys


async def test_smartsites_reads_extra_pages_with_their_roles():
    refs = await _ss_refs(
        BISMARCK_AGENDAS, date(2026, 7, 1), pages=[{"url": BISMARCK_MINUTES, "role": "minutes"}]
    )
    # The minutes filed under "JULY 16th" are for June 16 (their file name).
    assert _roles(refs) == {"agenda": 4, "minutes": 3}


async def test_smartsites_site_filter_drops_other_sites_files():
    """A page can link another district's files; ``config.site`` keeps one
    site's. Glen Rose links only its own (site 5017, old and new hosts)."""
    refs = await _ss_refs(GLEN_ROSE)
    assert await _ss_refs(GLEN_ROSE, site=5017) == refs
    assert await _ss_refs(GLEN_ROSE, site=9999) == []


def test_smartsites_find_day():
    assert smartsites.find_day("September 21st, 2026") == date(2026, 9, 21)
    assert smartsites.find_day("agenda_-_jan_12_2026") == date(2026, 1, 12)
    assert smartsites.find_day("Board Meeting 8-21-2025") == date(2025, 8, 21)
    assert smartsites.find_day("minutes 9-21-26") == date(2026, 9, 21)
    assert smartsites.find_day("2026-27 Calendar") is None


# ---------------------------------------------------------------------------
# The dry run, and the runs it recorded on the docket-ingester service
# ---------------------------------------------------------------------------

DRY = FIX / "dry_run"


def test_dry_run_targets_come_from_the_registry():
    every = dry.targets()
    assert {key for key, _ in every} == {"thrillshare", "smartsites"}
    assert all(src.url.startswith("http") for _, src in every)
    smartsites = dry.targets("smartsites")
    assert smartsites and all(key == "smartsites" for key, _ in smartsites)
    assert len(dry.targets(limit=3)) == 3
    one = dry.targets(bodies=["lake-hamilton-school-board"])
    assert [(k, s.body, s.config.get("skip")) for k, s in one] == [
        ("thrillshare", "lake-hamilton-school-board", "personnel action")
    ]


async def test_dry_run_reports_an_error_and_goes_on():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    runs = [
        ("smartsites", BodySource(body="a", key="page", url="https://a.example/board")),
        ("thrillshare", BodySource(body="b", key="page", url="https://b.example/")),
    ]
    lines: list[str] = []
    async with client:
        got = await dry.dry_run(runs, None, client, out=lines.append)
    assert [r["source"]["body"] for r in got] == ["a", "b"]
    assert all(r["error"].startswith("HTTPStatusError") for r in got)
    assert lines[0] == "a [smartsites] https://a.example/board"


def _replay(directory: Path) -> httpx.AsyncClient:
    index = json.loads((directory / "responses.json").read_text())["responses"]

    def handler(request: httpx.Request) -> httpx.Response:
        rec = index.get(str(request.url))
        if rec is None:
            return httpx.Response(404)
        headers = {"content-type": rec["content_type"]}
        if rec["location"]:
            headers["location"] = rec["location"]
        content = gzip.decompress((directory / "responses" / rec["file"]).read_bytes())
        return httpx.Response(rec["status"], content=content, headers=headers)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)


@pytest.mark.parametrize("name", sorted(p.name for p in DRY.iterdir()))
async def test_recorded_dry_runs_replay(name: str):
    """Each recorded run lists the same documents from its recorded responses."""
    directory = DRY / name
    recorded = json.loads((directory / "runs.json").read_text())
    since = date.fromisoformat(recorded["since"]) if recorded["since"] else None
    runs = [(r["adapter"], BodySource(**r["source"])) for r in recorded["runs"]]
    async with _replay(directory) as http:
        got = await dry.dry_run(runs, since, http, out=lambda _: None)
    assert got == recorded["runs"]
