"""Official portraits for The Square's members.

A wrong face on a real person breaks the reader's trust, so a member gets a
photo only from a source that publishes that person's portrait, and never by
search, social media or a guess.

State legislators: the portrait ArkLeg publishes for each member id. It is the
same rule the media module uses (``legtrack_media.platform.arkleg_photo_url``),
copied here because the platform API does not import the media module.

Local members: only an image on the body's own roster page (``ROSTER_PAGES``),
paired with a member by the name printed next to it on that page, and only
after a person approves the pairing. The steps:

1. ``scripts/docket_member_photos.py review <slug>`` reads the roster page,
   pairs each portrait with a member (``pair_photos``), checks each image and
   writes ``photo_review/<slug>.json`` plus a contact sheet
   ``photo_review/<slug>.html`` for the person who checks it. Every entry
   starts with ``approved: false``.
2. The person looks at each face next to the printed name and the roster link,
   and sets ``approved: true``, ``reviewed_by`` and ``reviewed_at`` on the
   ones that are right.
3. ``scripts/docket_member_photos.py apply <slug>`` writes the approved photos
   to ``local_members.photo_url`` and ``photo_source_id`` (the roster page's
   source row), clears any photo the file no longer approves, and logs each
   change in ``local_change_log``.
4. ``scripts/docket_member_photos.py mirror`` fetches each approved photo once
   more and keeps our own copy (``local_photo_copies``), but only when the
   bytes are the ones the reviewer saw (same SHA-256). The API serves that copy
   (``GET /api/docket/photos/{sha256}.{ext}``), so a county site that refuses a
   browser's image request no longer turns a face into initials. A member
   whose approved photo has no copy shows no photo.

The docket-ingester re-checks each copy against its origin at most once a day
(``recheck_copies``). Different bytes there are flagged for review in the
copy row and on ``GET /api/docket/health``; the approved copy keeps being
served and is never replaced without a new review.

Photos reach only clients that send the ``photos-v1`` capability
(docs/docket-contract.md).
"""

from __future__ import annotations

import hashlib
import html as htmllib
import json
import logging
import re
import unicodedata
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup, Tag
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from . import polite
from .models import LocalBody, LocalChangeLog, LocalMember, LocalPhotoCopy, LocalSourceDocument
from .parsing import squash

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# State legislators
# ---------------------------------------------------------------------------

ARKLEG_PHOTO_BIENNIUM = "2025"


def arkleg_photo_url(arkleg_member_id: str | None, chamber: str | None) -> str | None:
    """ArkLeg's portrait of a legislator, or None without a numeric member id
    and a chamber. The image may still be missing for a member; the app falls
    back to initials when it does not load."""
    if not arkleg_member_id or not arkleg_member_id.isdigit():
        return None
    seat = {"H": "House", "S": "Senate"}.get((chamber or "").strip().upper())
    if seat is None:
        return None
    return (
        f"https://arkleg.state.ar.us/Content/photos/{ARKLEG_PHOTO_BIENNIUM}"
        f"/{seat}/{arkleg_member_id}_sm.jpg"
    )


# ---------------------------------------------------------------------------
# Local members: the roster pages photos may come from
# ---------------------------------------------------------------------------

# Body slug -> the body's own roster page. A page is listed only when it prints
# each member's portrait next to that member's name. Each URL is also the
# body's roster source row, which becomes the photo's source.
ROSTER_PAGES: dict[str, str] = {
    "garland-quorum-court": "https://www.garlandcounty.org/m/directory/department?did=37",
    "hot-springs-board": "https://www.hotspringsar.gov/223/Board-of-Directors",
    "pope-quorum-court": "https://www.popecountyar.gov/justices-of-peace",
    "pulaski-quorum-court": "https://www.pulaskicounty.net/quorum-court",
}

REVIEW_DIR = Path(__file__).resolve().parent / "photo_review"

_HONORIFICS = {"dr", "mr", "mrs", "ms", "miss", "rev", "hon", "justice", "jp"}
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv"}
# Stock images sites put where a portrait is missing.
_PLACEHOLDER = re.compile(
    r"place\s*holder|silhouette|no[-_ ]?(?:photo|image|picture)|"
    r"default[-_ ]?(?:user|avatar|profile|photo)|blank[-_ ]?(?:profile|avatar|photo)",
    re.I,
)
# A real portrait is more than a few hundred bytes.
MIN_IMAGE_BYTES = 2_000


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", _fold(text))


def name_tokens(full_name: str) -> tuple[str, str] | None:
    """The first and last name a page must print for a member: honorifics,
    suffixes, initials and a quoted nickname in parentheses aside ("Dr. Brian
    Peters" -> brian, peters; "Ronald (Nub) Hunter" -> ronald, hunter)."""
    words = [
        w
        for w in _words(re.sub(r"\([^)]*\)", " ", full_name))
        if w not in _HONORIFICS and w not in _SUFFIXES and len(w) > 1
    ]
    if len(words) < 2:
        return None
    return words[0], words[-1]


@dataclass
class Pairing:
    member_id: str
    member_name: str
    photo_url: str
    # The words printed with the photo, as the reviewer should see them.
    printed: str
    # "same block": the photo and the name share a block of the page;
    # "cell below": a table puts the name in the cell under the photo.
    how: str
    alt: str | None


@dataclass
class Skipped:
    photo_url: str
    reason: str
    printed: str | None = None


def _named(text: str, members: Sequence[tuple[str, tuple[str, str]]]) -> list[str]:
    have = set(_words(text))
    return [mid for mid, (first, last) in members if first in have and last in have]


def _images(tag: Tag) -> list[Tag]:
    return [i for i in tag.find_all("img") if i.get("src")]


def _table_grid(table: Tag) -> dict[tuple[int, int], Tag]:
    """(row, column) -> cell, with rowspan and colspan filled in."""
    grid: dict[tuple[int, int], Tag] = {}
    rows = [r for r in table.find_all("tr") if r.find_parent("table") is table]
    for r, tr in enumerate(rows):
        c = 0
        for cell in tr.find_all(["td", "th"], recursive=False):
            while (r, c) in grid:
                c += 1
            span_r = int(cell.get("rowspan") or 1)
            span_c = int(cell.get("colspan") or 1)
            for dr in range(span_r):
                for dc in range(span_c):
                    grid[(r + dr, c + dc)] = cell
            c += span_c
    return grid


def _cell_below(img: Tag) -> Tag | None:
    cell = img.find_parent(["td", "th"])
    table = cell.find_parent("table") if cell else None
    if cell is None or table is None:
        return None
    grid = _table_grid(table)
    spots = [rc for rc, t in grid.items() if t is cell]
    if not spots:
        return None
    bottom = max(r for r, _ in spots)
    cols = sorted({c for _, c in spots})
    below = {grid.get((bottom + 1, c)) for c in cols}
    if len(below) != 1:
        return None
    return below.pop()


def pair_photos(
    page_html: str, page_url: str, members: Sequence[tuple[str, str]]
) -> tuple[list[Pairing], list[Skipped]]:
    """Pair each image on a roster page with the one member whose name is
    printed next to it.

    ``members`` is (member id, full name) for the body's sitting members. An
    image pairs when the smallest block of the page that holds it and no other
    image prints exactly one member's first and last name, or, in a table that
    puts names under photos, when the cell directly below prints exactly one.
    An image whose alt text names a different member, and a member with two
    different images, are skipped. The alt text is never what pairs.
    """
    soup = BeautifulSoup(page_html, "html.parser")
    for t in soup(["script", "style", "noscript", "head"]):
        t.decompose()
    named = [(mid, tok) for mid, name in members if (tok := name_tokens(name))]
    names = dict(members)
    found: list[Pairing] = []
    skipped: list[Skipped] = []
    for img in _images(soup):
        url = urljoin(page_url, img["src"].strip())
        alt = squash(img.get("alt") or "") or None
        hit: tuple[str, str, str] | None = None  # member id, printed, how
        block: Tag | None = img
        while block is not None and block.parent is not None:
            block = block.parent
            if len(_images(block)) > 1:
                break
            text = squash(block.get_text(" "))
            ids = _named(text, named)
            if len(ids) == 1:
                hit = (ids[0], text, "same block")
                break
            if len(ids) > 1:
                skipped.append(
                    Skipped(url, "the block around it names more than one member", text[:200])
                )
                block = None
                break
        if hit is None and block is not None:
            below = _cell_below(img)
            if below is not None and not _images(below):
                text = squash(below.get_text(" "))
                ids = _named(text, named)
                if len(ids) == 1:
                    hit = (ids[0], text, "cell below")
        if hit is None:
            if block is not None:
                skipped.append(Skipped(url, "no member's name printed next to it"))
            continue
        mid, printed, how = hit
        others = [m for m in _named(alt or "", named) if m != mid]
        if others:
            skipped.append(Skipped(url, f"alt text names {names[others[0]]}", printed[:200]))
            continue
        found.append(Pairing(mid, names[mid], url, printed[:200], how, alt))

    by_member: dict[str, list[Pairing]] = {}
    for p in found:
        by_member.setdefault(p.member_id, []).append(p)
    pairs: list[Pairing] = []
    for mid, ps in by_member.items():
        if len({p.photo_url for p in ps}) > 1:
            for p in ps:
                skipped.append(
                    Skipped(p.photo_url, f"one of two photos next to {names[mid]}", p.printed)
                )
            continue
        pairs.append(ps[0])
    return pairs, skipped


def looks_like_placeholder(url: str) -> bool:
    """The image's own address names a placeholder ("no-photo.png")."""
    return bool(_PLACEHOLDER.search(url))


def alt_says_placeholder(alt: str | None) -> bool:
    """Alt text that names a placeholder. Not proof: Pope County's real
    portraits carry the leftover alt "Pic Placeholder.jpg", so this only
    flags the entry for the reviewer."""
    return bool(_PLACEHOLDER.search(alt or ""))


# ---------------------------------------------------------------------------
# Review files
# ---------------------------------------------------------------------------


async def check_image(client: httpx.AsyncClient, url: str) -> dict:
    """Fetch an image once: status, type, size and digest, or why it failed."""
    return (await fetch_image(client, url))[0]


async def fetch_image(client: httpx.AsyncClient, url: str) -> tuple[dict, bytes]:
    """``check_image`` plus the bytes (empty when the fetch failed)."""
    try:
        resp = await client.get(url, extensions=polite.extensions(polite.REFERENCE))
    except httpx.HTTPError as exc:
        return {"ok": False, "problem": f"fetch failed: {type(exc).__name__}"}, b""
    ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
    body = resp.content
    out = {
        "status": resp.status_code,
        "content_type": ctype or None,
        "bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest() if body else None,
    }
    if resp.status_code != 200:
        out["problem"] = f"HTTP {resp.status_code}"
    elif not ctype.startswith("image/"):
        out["problem"] = f"not an image ({ctype or 'no type'})"
    elif len(body) < MIN_IMAGE_BYTES:
        out["problem"] = f"too small to be a portrait ({len(body)} bytes)"
    out["ok"] = "problem" not in out
    return out, body


def _seat_order(m: LocalMember) -> tuple:
    n = m.seat_number or ""
    return (m.seat_kind != "mayor", int(n) if n.isdigit() else 999, m.full_name)


async def build_review(
    db: AsyncSession,
    client: httpx.AsyncClient,
    slug: str,
    *,
    previous: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """Read a body's roster page and return its review file (not yet written).

    An approval in ``previous`` carries over only when the member, the photo
    URL and the image bytes are all unchanged.
    """
    url = ROSTER_PAGES[slug]
    body = (await db.execute(select(LocalBody).where(LocalBody.slug == slug))).scalar_one()
    src = (
        await db.execute(select(LocalSourceDocument).where(LocalSourceDocument.url == url))
    ).scalar_one_or_none()
    if src is None or src.kind != "roster":
        raise ValueError(f"{url} is not a roster source row; run the body's collector first")
    members = (
        (
            await db.execute(
                select(LocalMember).where(
                    LocalMember.body_id == body.id, LocalMember.active.is_(True)
                )
            )
        )
        .scalars()
        .all()
    )
    resp = await client.get(url, extensions=polite.extensions(polite.LISTING))
    resp.raise_for_status()
    pairs, skipped = pair_photos(
        resp.text, str(resp.url), [(str(m.id), m.full_name) for m in members]
    )
    checks = {p.photo_url: await check_image(client, p.photo_url) for p in pairs}
    shared = Counter(c.get("sha256") for c in checks.values() if c.get("sha256"))
    kept = {
        (e["member_id"], e["photo_url"], (e.get("image") or {}).get("sha256")): e
        for e in (previous or {}).get("entries", [])
        if e.get("approved") is True
    }
    by_member = {p.member_id: p for p in pairs}
    entries = []
    for m in sorted(members, key=_seat_order):
        p = by_member.get(str(m.id))
        entry: dict = {
            "member_id": str(m.id),
            "member_name": m.full_name,
            "seat": m.seat_label,
            "photo_url": None,
            "printed_on_page": None,
            "alt": None,
            "how": None,
            "image": None,
            "status": "no photo on the page",
            "note": None,
            "approved": False,
            "reviewed_by": None,
            "reviewed_at": None,
        }
        if p is not None:
            check = checks[p.photo_url]
            entry.update(
                photo_url=p.photo_url,
                printed_on_page=p.printed,
                alt=p.alt,
                how=p.how,
                image={k: check.get(k) for k in ("content_type", "bytes", "sha256")},
            )
            if not check["ok"]:
                entry["status"] = f"image failed: {check['problem']}"
            elif looks_like_placeholder(p.photo_url):
                entry["status"] = "placeholder (by its address)"
            elif shared[check["sha256"]] > 1:
                entry["status"] = "placeholder (same image as another member)"
            else:
                entry["status"] = "candidate"
                if alt_says_placeholder(p.alt):
                    entry["note"] = (
                        f"The alt text reads {p.alt!r}. Check that this is a real portrait."
                    )
                prior = kept.get((entry["member_id"], p.photo_url, check["sha256"]))
                if prior:
                    for k in ("approved", "reviewed_by", "reviewed_at"):
                        entry[k] = prior[k]
        entries.append(entry)
    return {
        "body_id": str(body.id),
        "body_slug": slug,
        "body_name": body.name,
        "roster_url": url,
        "roster_source_id": str(src.id),
        "fetched_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
        "rule": (
            "Each photo is paired with a member only by the name printed next to it on "
            "the body's own roster page. A person checks every candidate and sets "
            "approved, reviewed_by and reviewed_at. Nothing is shown until then."
        ),
        "counts": dict(Counter(e["status"].split(" (")[0].split(":")[0] for e in entries)),
        "entries": entries,
        "skipped": [asdict(s) for s in skipped],
    }


def review_paths(slug: str, root: Path = REVIEW_DIR) -> tuple[Path, Path]:
    return root / f"{slug}.json", root / f"{slug}.html"


def read_review(slug: str, root: Path = REVIEW_DIR) -> dict | None:
    path = review_paths(slug, root)[0]
    return json.loads(path.read_text()) if path.exists() else None


def write_review(review: dict, root: Path = REVIEW_DIR) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    jpath, hpath = review_paths(review["body_slug"], root)
    jpath.write_text(json.dumps(review, indent=2, ensure_ascii=False) + "\n")
    hpath.write_text(contact_sheet(review))
    return jpath, hpath


def contact_sheet(review: dict) -> str:
    """A page for the reviewer: each face beside the name the page printed."""
    e = htmllib.escape
    cards = []
    for x in review["entries"]:
        img = (
            f'<img src="{e(x["photo_url"])}" alt="" loading="lazy">'
            if x["photo_url"]
            else '<div class="none">No photo</div>'
        )
        ok = x["status"] == "candidate"
        cards.append(
            f'<figure class="{"ok" if ok else "no"}">{img}<figcaption>'
            f"<b>{e(x['member_name'])}</b><span>{e(x['seat'] or '')}</span>"
            f"<span>Printed on the page: {e(x['printed_on_page'] or 'nothing')}</span>"
            f"<span>Status: {e(x['status'])}</span>"
            + (f"<span><b>Check:</b> {e(x['note'])}</span>" if x.get("note") else "")
            + f"<span>Photo: {e(x['photo_url'] or '')}</span>"
            f"<span>Approved: {'yes, by ' + e(x['reviewed_by'] or '') if x['approved'] else 'not yet'}</span>"
            "</figcaption></figure>"
        )
    skipped = "".join(f"<li>{e(s['photo_url'])}: {e(s['reason'])}</li>" for s in review["skipped"])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Photo review: {e(review["body_name"])}</title>
<style>
body {{ font: 15px/1.4 system-ui, sans-serif; margin: 24px; color: #1c1c1c; background: #fafaf7; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 16px; }}
figure {{ margin: 0; padding: 10px; background: #fff; border: 2px solid #ddd; border-radius: 8px; }}
figure.ok {{ border-color: #3a7d44; }}
figure img, .none {{ width: 100%; aspect-ratio: 4 / 5; object-fit: cover; object-position: top; background: #eee; }}
.none {{ display: grid; place-items: center; color: #777; }}
figcaption {{ display: grid; gap: 2px; margin-top: 8px; font-size: 13px; }}
figcaption b {{ font-size: 15px; }}
</style></head><body>
<h1>{e(review["body_name"])}</h1>
<p>Roster page: <a href="{e(review["roster_url"])}">{e(review["roster_url"])}</a>. Read {e(review["fetched_at"])}.</p>
<p>{e(review["rule"])} Green borders are candidates. Approve in {e(review["body_slug"])}.json.</p>
<div class="grid">{"".join(cards)}</div>
<h2>Images not paired</h2><ul>{skipped or "<li>None</li>"}</ul>
</body></html>
"""


def approved_entries(review: dict) -> list[dict]:
    """The entries a person approved: status "candidate", ``approved: true``,
    a reviewer, a review time and a photo URL."""
    return [
        e
        for e in review["entries"]
        if e.get("approved") is True
        and e.get("reviewed_by")
        and e.get("reviewed_at")
        and e.get("status") == "candidate"
        and e.get("photo_url")
    ]


async def apply_review(db: AsyncSession, review: dict) -> dict[str, int]:
    """Write a body's approved photos to its members and clear the rest.

    Only an entry with status "candidate", ``approved: true``, a reviewer and
    a review time counts. The roster source must be the page listed for the
    body in ``ROSTER_PAGES``.
    """
    slug = review["body_slug"]
    url = ROSTER_PAGES.get(slug)
    if url is None or review["roster_url"] != url:
        raise ValueError(f"{slug}: the review's roster page is not the listed one")
    src = await db.get(LocalSourceDocument, uuid.UUID(review["roster_source_id"]))
    if src is None or src.url != url or src.kind != "roster":
        raise ValueError(f"{slug}: the roster source row does not match {url}")
    body = (await db.execute(select(LocalBody).where(LocalBody.slug == slug))).scalar_one()
    if str(body.id) != review["body_id"]:
        raise ValueError(f"{slug}: the review is for another body")
    approved = {e["member_id"]: e["photo_url"] for e in approved_entries(review)}
    counts = Counter[str]()
    members = (
        (await db.execute(select(LocalMember).where(LocalMember.body_id == body.id)))
        .scalars()
        .all()
    )
    for m in members:
        new = approved.get(str(m.id))
        new_src = src.id if new else None
        if m.photo_url == new and m.photo_source_id == new_src:
            counts["unchanged"] += 1
            continue
        db.add(
            LocalChangeLog(
                table_name="local_members",
                row_id=str(m.id),
                field="photo_url",
                old_value=m.photo_url,
                new_value=new,
                source_id=src.id,
            )
        )
        m.photo_url, m.photo_source_id = new, new_src
        # A copy belongs to the photo it was made from; mirror makes the new one.
        m.photo_sha256 = None
        counts["set" if new else "cleared"] += 1
    unknown = set(approved) - {str(m.id) for m in members}
    if unknown:
        raise ValueError(f"{slug}: approved entries for members not in the body: {sorted(unknown)}")
    await db.flush()
    return dict(counts)


# ---------------------------------------------------------------------------
# Local members: our copy of each approved photo
# ---------------------------------------------------------------------------

# The image types a copy may hold, and the extension its URL ends in.
PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
PHOTO_ROUTE = "/api/docket/photos"
# How often the ingester fetches a copy's origin again to compare.
RECHECK_EVERY = timedelta(days=1)


def copy_url(sha256: str | None, content_type: str | None) -> str | None:
    """Where the API serves our copy, or None without one."""
    ext = PHOTO_TYPES.get(content_type or "")
    if not sha256 or ext is None:
        return None
    return f"{get_settings().api_public_base_url.rstrip('/')}{PHOTO_ROUTE}/{sha256}.{ext}"


async def mirror_review(
    db: AsyncSession, client: httpx.AsyncClient, review: dict, now: datetime
) -> dict:
    """Copy each approved photo a member carries and point the member at it.

    A copy is made only from bytes whose SHA-256 is the one in the review
    (what the reviewer saw). Different bytes at the URL are reported and not
    stored: the image changed after the review and needs a new one. A copy
    already held is not fetched again.
    """
    counts = Counter[str]()
    problems: list[str] = []
    for e in approved_entries(review):
        name = e.get("member_name") or e["member_id"]
        m = await db.get(LocalMember, uuid.UUID(e["member_id"]))
        want = (e.get("image") or {}).get("sha256")
        if m is None or m.photo_url != e["photo_url"] or m.photo_source_id is None:
            counts["not_applied"] += 1
            problems.append(f"{name}: the approval is not applied; run apply first")
            continue
        if not want:
            counts["no_digest"] += 1
            problems.append(f"{name}: the review has no image digest; review it again")
            continue
        copy = await db.get(LocalPhotoCopy, want)
        if copy is None:
            got, data = await fetch_image(client, e["photo_url"])
            if not got["ok"]:
                counts["failed"] += 1
                problems.append(f"{name}: {got['problem']} at {e['photo_url']}")
                continue
            if got["sha256"] != want:
                counts["changed"] += 1
                problems.append(
                    f"{name}: {e['photo_url']} now serves a different image"
                    f" ({got['sha256'][:12]}, approved {want[:12]}); review it again"
                )
                continue
            if got["content_type"] not in PHOTO_TYPES:
                counts["unsupported"] += 1
                problems.append(f"{name}: {got['content_type']} is not a type we serve")
                continue
            db.add(
                LocalPhotoCopy(
                    sha256=want,
                    content_type=got["content_type"],
                    data=data,
                    size=len(data),
                    origin_url=e["photo_url"],
                    fetched_at=now,
                    checked_at=now,
                    check_status="same",
                )
            )
            await db.flush()
            counts["copied"] += 1
        if m.photo_sha256 == want:
            counts["unchanged"] += 1
            continue
        db.add(
            LocalChangeLog(
                table_name="local_members",
                row_id=str(m.id),
                field="photo_sha256",
                old_value=m.photo_sha256,
                new_value=want,
                source_id=m.photo_source_id,
            )
        )
        m.photo_sha256 = want
        counts["pointed"] += 1
    await db.flush()
    return {"counts": dict(counts), "problems": problems}


async def prune_copies(db: AsyncSession) -> int:
    """Delete copies no member points at (an approval withdrawn or replaced)."""
    used = select(LocalMember.photo_sha256).where(LocalMember.photo_sha256.is_not(None))
    res = await db.execute(delete(LocalPhotoCopy).where(LocalPhotoCopy.sha256.not_in(used)))
    return res.rowcount or 0


async def recheck_copies(
    db: AsyncSession,
    client: httpx.AsyncClient,
    now: datetime,
    every: timedelta = RECHECK_EVERY,
) -> dict[str, int]:
    """Fetch the origin of each copy in use that was not checked within
    ``every`` and compare it with the approved bytes.

    "same": the origin still serves the approved image. "changed": it serves
    different bytes, or says the image is gone (404 or 410); a person reviews
    it, and the approved copy keeps being served. "failed": no answer to judge
    (a refusal, an error); tried again next time. Nothing here replaces a copy.
    """
    used = select(LocalMember.photo_sha256).where(LocalMember.photo_sha256.is_not(None))
    rows = (
        (
            await db.execute(
                select(LocalPhotoCopy)
                .where(LocalPhotoCopy.sha256.in_(used))
                .where(
                    or_(
                        LocalPhotoCopy.checked_at.is_(None),
                        LocalPhotoCopy.checked_at <= now - every,
                    )
                )
                .order_by(LocalPhotoCopy.checked_at.asc().nulls_first())
            )
        )
        .scalars()
        .all()
    )
    counts = Counter[str]()
    for c in rows:
        got, _ = await fetch_image(client, c.origin_url)
        c.checked_at = now
        if got.get("status") == 200 and got.get("sha256") == c.sha256:
            c.check_status, c.check_sha256, c.check_note, c.changed_at = "same", None, None, None
        elif got.get("status") == 200 or got.get("status") in (404, 410):
            c.check_status = "changed"
            c.check_sha256 = got.get("sha256")
            c.check_note = got.get("problem") or "a different image"
            c.changed_at = c.changed_at or now
            log.warning(
                "docket photo changed at its source: %s (%s); the approved copy stays",
                c.origin_url,
                c.check_note,
            )
        else:
            c.check_status, c.check_note = "failed", got.get("problem")
        counts[c.check_status] += 1
    await db.flush()
    return dict(counts)
