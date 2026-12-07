"""Official member portraits: pairing photos to names on saved roster pages.

The roster pages are the bodies' own pages, saved 2026-10-27. The member lists
are the sitting members in the golden snapshot.
"""

from __future__ import annotations

import gzip
from pathlib import Path

import httpx
import pytest

from legtrack_platform.docket import photos

FIX = Path(__file__).parent / "fixtures" / "docket"

MEMBERS = {
    "garland-quorum-court": [
        "Micah Braughton",
        "Debbie McGrew",
        "Thomas Anderson",
        "Jeremy Brown",
        "Alan Floyd",
        "Dayton Myers",
        "Ralf Bailes",
        "Ben Hooten",
        "Jimmy Young",
        "Susan Garner Jones",
        "Ralph Edds",
        "Dr. Brian Peters",
        "Ronald (Nub) Hunter",
    ],
    "hot-springs-board": [
        "Phyllis Beard",
        "Pat McCabe",
        "Dudley Webb, III",
        "Marcia Dobbs-Smith",
        "Karen Garcia",
        "Erin Holliday",
        "Steve Trusty",
    ],
    "pope-quorum-court": [
        "Doug Skelton",
        "Leo Cantu",
        "Phillip Haney",
        "Blake Tarpley",
        "Ronnie Wilbanks",
        "Jamie Jackson",
        "David Ivy",
        "Margaret Motley",
        "Suzanne McCall",
        "Jordan Sowers",
        "Tim Whittenburg",
        "Jackie Heflin",
        "Bill Sparks",
    ],
    "pulaski-quorum-court": [
        "Tina Ward",
        "Julie Blackwood",
        "Douglas House",
        "Patricia Young-Baker",
        "Donna Massey",
        "Kathy Lewison",
        "Staci Medlock",
        "Paul Elliott",
        "Rebekah L. Davis",
        "Luke McCoy",
        "Natalie Capps",
        "Aaron Robinson",
        "Curtis Keith",
        "Steven Person",
        "Dianne Curry",
    ],
}


def _pair(slug: str):
    html = gzip.decompress((FIX / f"roster_{slug}.html.gz").read_bytes()).decode()
    names = MEMBERS[slug]
    pairs, skipped = photos.pair_photos(html, photos.ROSTER_PAGES[slug], [(n, n) for n in names])
    return {p.member_name: p for p in pairs}, skipped


def test_arkleg_photo_url():
    assert photos.arkleg_photo_url("339", "S") == (
        "https://arkleg.state.ar.us/Content/photos/2025/Senate/339_sm.jpg"
    )
    assert photos.arkleg_photo_url("603", "h").endswith("/House/603_sm.jpg")
    assert photos.arkleg_photo_url(None, "S") is None
    assert photos.arkleg_photo_url("abc", "S") is None
    assert photos.arkleg_photo_url("339", "J") is None


def test_name_tokens():
    assert photos.name_tokens("Dr. Brian Peters") == ("brian", "peters")
    assert photos.name_tokens("Ronald (Nub) Hunter") == ("ronald", "hunter")
    assert photos.name_tokens("Dudley Webb, III") == ("dudley", "webb")
    assert photos.name_tokens("Rebekah L. Davis") == ("rebekah", "davis")
    assert photos.name_tokens("Patricia Young-Baker") == ("patricia", "baker")
    assert photos.name_tokens("Madonna") is None


@pytest.mark.parametrize("slug", sorted(MEMBERS))
def test_every_member_pairs_once_from_their_own_block(slug):
    got, _ = _pair(slug)
    assert set(got) == set(MEMBERS[slug])
    assert len({p.photo_url for p in got.values()}) == len(got)
    for name, p in got.items():
        first, last = photos.name_tokens(name)
        printed = p.printed.lower()
        assert first in printed and last in printed, (name, p.printed)


def test_pope_pairs_by_the_printed_name():
    got, skipped = _pair("pope-quorum-court")
    p = got["Ronnie Wilbanks"]
    assert p.how == "same block"
    assert p.photo_url == "https://www.popecountyar.gov/plugins/show_image.php?id=893"
    assert p.printed.startswith("Justice Ronnie Wilbanks District 4")
    # Site logos print no member's name and pair with nobody.
    assert all(s.reason == "no member's name printed next to it" for s in skipped)


def test_hot_springs_pairs_by_the_cell_below_with_the_mayor_rowspan():
    got, _ = _pair("hot-springs-board")
    assert {p.how for p in got.values()} == {"cell below"}
    assert got["Pat McCabe"].printed.startswith("Pat McCabe , Mayor")
    assert got["Dudley Webb, III"].printed.startswith("Dudley Webb, III , Director - District 4")


def test_pulaski_pairs_an_image_with_empty_alt_by_its_card():
    got, _ = _pair("pulaski-quorum-court")
    p = got["Steven Person"]
    assert not p.alt
    assert p.photo_url.endswith("person-cropped.jpg")
    assert p.printed.startswith("Steven Person District 5")


def test_garland_honorific_and_nickname():
    got, _ = _pair("garland-quorum-court")
    assert got["Dr. Brian Peters"].printed.startswith(
        "Dr. Brian Peters Justice of the Peace District 9"
    )
    assert got["Ronald (Nub) Hunter"].printed.startswith("Ronald (Nub) Hunter Justice of the Peace")


def test_alt_naming_another_member_is_skipped():
    html = """
    <div><img src="/a.jpg" alt="Jane Roe"><p>John Doe, District 1</p></div>
    <div><img src="/b.jpg" alt=""><p>Jane Roe, District 2</p></div>
    """
    pairs, skipped = photos.pair_photos(
        html, "https://example.gov/roster", [("1", "John Doe"), ("2", "Jane Roe")]
    )
    assert [(p.member_id, p.photo_url) for p in pairs] == [("2", "https://example.gov/b.jpg")]
    assert skipped[0].reason == "alt text names Jane Roe"


def test_two_photos_for_one_member_are_both_skipped():
    html = """
    <div><img src="/a.jpg"><p>John Doe</p></div>
    <div><img src="/b.jpg"><p>John Doe, Chair</p></div>
    """
    pairs, skipped = photos.pair_photos(html, "https://example.gov/", [("1", "John Doe")])
    assert pairs == []
    assert {s.photo_url for s in skipped} == {
        "https://example.gov/a.jpg",
        "https://example.gov/b.jpg",
    }


def test_a_block_naming_two_members_pairs_nobody():
    html = "<div><img src='/group.jpg'><p>John Doe and Jane Roe at the meeting</p></div>"
    pairs, skipped = photos.pair_photos(
        html, "https://example.gov/", [("1", "John Doe"), ("2", "Jane Roe")]
    )
    assert pairs == []
    assert skipped[0].reason == "the block around it names more than one member"


def test_placeholder():
    assert photos.looks_like_placeholder("https://x.gov/images/no-photo.png")
    assert not photos.looks_like_placeholder(
        "https://www.popecountyar.gov/plugins/show_image.php?id=893"
    )
    # Pope County's real portraits carry this alt; it only flags the entry.
    assert photos.alt_says_placeholder("Pic Placeholder.jpg")
    assert not photos.alt_says_placeholder("Profile picture of Alan Floyd")


@pytest.mark.asyncio
async def test_check_image():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/ok.jpg":
            return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"x" * 5000)
        if req.url.path == "/tiny.jpg":
            return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"x" * 10)
        if req.url.path == "/page":
            return httpx.Response(200, headers={"content-type": "text/html"}, content=b"x" * 5000)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ok = await photos.check_image(client, "https://x.gov/ok.jpg")
        assert ok["ok"] and ok["bytes"] == 5000 and len(ok["sha256"]) == 64
        assert (await photos.check_image(client, "https://x.gov/tiny.jpg"))["problem"].startswith(
            "too small"
        )
        assert (await photos.check_image(client, "https://x.gov/page"))["problem"] == (
            "not an image (text/html)"
        )
        assert (await photos.check_image(client, "https://x.gov/gone.jpg"))["problem"] == "HTTP 404"


def test_copy_url():
    sha = "a" * 64
    assert photos.copy_url(sha, "image/png") == (
        f"https://api.example.org/api/docket/photos/{sha}.png"
    )
    assert photos.copy_url(sha, "image/svg+xml") is None
    assert photos.copy_url(None, "image/jpeg") is None
