"""The org review desk: a committee reads each week's bills and refers them to sections.

An organization (a Clerk organization) routes bills to analysts and sections
by content. It can also enable lanes by last digit. Each member keeps their own
review of a bill (status, recommendation, note, the sections they would send
it to). An admin keeps the organization's decisions apart from any one
reviewer's: its adopted position and its referral to sections. Staff then pull
one list per section: the bills referred to it, or proposed for it by a
reviewer, with the respond-by date.

Routes (all signed in, all under /api):

    GET    /org/review                                         desk, bills, me
    PUT    /org/review/config                                  config, session or digit-lane flag (admin)
    POST   /org/review/routing-rules                           add a content-based route (editor)
    DELETE /org/review/routing-rules/{rule_id}                   remove a route (editor)
    PUT    /org/review/sections                                {sections} (admin)
    GET    /org/review/members                                 the organization's members (admin)
    PUT    /org/review/lanes/{digit}                           {userId} or {userId: null} (admin)
    PUT    /org/review/bills/{session}/{bill}/review           the caller's own review
    PUT    /org/review/bills/{session}/{bill}/position         {position, basis} or {position: null} (admin)
    PUT    /org/review/bills/{session}/{bill}/referral         {sections, kind?, respondBy?} or {sections: []} (admin)
    POST   /org/review/bills/{session}/{bill}/annotations      {docId, start, end, quote, comment?}
    DELETE /org/review/bills/{session}/{bill}/annotations/{id} the author or an admin
    GET    /org/review/queue?digit&from&to&session             the desk session's bills by last digit
    GET    /org/review/sections/{id}/report                    one section's bills; reads only

Who may do what mirrors the organization follows (api/follows.py): the
organization is always the session token's ACTIVE organization, so a member
can only read or write the organization they are signed in as, and a token
with no active organization is refused (403). Roles map as in org_roles.py,
read from the token or, when it carries none, from the member's membership:
viewers read, editors manage routing rules and write their own reviews and
annotations, and admins and owners make the admin-only writes. Responses are never cached. Every write is
recorded in the organization's audit log (org_audit.py) by bill and field,
never by review content.

Each member's review keeps the bill's newest version and amendment count from
when it was saved (or what the app says it showed, as `reviewed_version_id`
and `reviewed_amendment_count` in the write). A write that only marks actions
seen keeps the earlier baseline. Every review read back carries
`amended_since_review` when the bill has moved since (review_baseline.py).

Each member's review is its own row, and every write touches one bill and one
person, so reviewers saving at once never overwrite each other. Lane edits
lock the desk row.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from .. import entitlements, org_audit, org_review_routing, review_baseline
from ..auth import active_org_id, get_clerk_claims
from ..bill_sponsor_view import LEAD_SPONSOR_JOIN, SPONSOR_SQL
from ..config import get_settings
from ..db import get_session
from ..org_roles import RANK, Workspace, lower_to_viewer, map_clerk_role
from ..report_access import require_report_access
from ..team_roles import bills_on_lists, require_markup, tier
from ..visibility import hidden_refs, ref_key
from ..watch_list_scope import left_organization, visible_lists

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

router = APIRouter(tags=["org-review"])

PLACEHOLDER_REVIEWER = "[Reviewer]"
# The caller's name when Clerk cannot say; a review keeps its stored name rather than take this.
UNNAMED = "A member"
STATUSES = ("unread", "screened", "reviewed", "needs_discussion")
RECOMMENDATIONS = ("none", "support", "oppose", "neutral", "refer", "monitor", "amend")
POSITIONS = ("support", "oppose", "neutral", "monitor", "amend")
REFER_KINDS = ("comment", "information")
BILL_TYPES = ("HB", "SB", "HR", "SR", "HJR", "SJR", "HCR", "SCR", "HMR", "SMR")
# The session a desk reviews until an admin moves it. Fixed on purpose: a
# default read from the date would move a desk to a new session unasked.
DEFAULT_SESSION = "2027R"
DEFAULT_BILL_TYPES = ["HB", "SB"]
JURISDICTION = "AR"

NOTE_MAX = 2000
BASIS_MAX = 500
SECTIONS_MAX = 80
SECTION_PICKS_MAX = 40
ANNOTATIONS_MAX = 300
QUOTE_MAX = 600
COMMENT_MAX = 500
LABEL_MAX = 60
SECTION_NAME_MAX = 80
SECTION_ID_MAX = 60
QUEUE_MAX = 3000

SECTION_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SESSION = re.compile(r"^20\d{2}(R|F|S\d)$")
USER_ID = re.compile(r"^user_[A-Za-z0-9]{6,60}$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SEEN = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d{1,3})?)?Z)?$")
BILL = re.compile(r"^\s*([A-Za-z]{2,3})\s*0*(\d{1,5})\s*$")

NO_STORE = {"Cache-Control": "private, no-store"}


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": "bad_review", "message": detail})


def _refuse(code: int, name: str, message: str) -> HTTPException:
    return HTTPException(status_code=code, detail={"code": name, "message": message})


# ---------------------------------------------------------------------------
# Who is calling
# ---------------------------------------------------------------------------


def token_org_role(claims: dict) -> str | None:
    """The token's role in its active organization. v1 carries `org_role`
    ("org:admin"); v2 nests it as `o.rol` ("admin")."""
    role = claims.get("org_role")
    if isinstance(role, str) and role:
        return role
    o = claims.get("o")
    if isinstance(o, dict) and isinstance(o.get("rol"), str) and o["rol"]:
        return o["rol"]
    return None


_MEMBER_CACHE: dict[str, tuple[list[dict] | None, float]] = {}
MEMBER_CACHE_S = 60.0


async def clerk_members(org_id: str) -> list[dict] | None:
    """The organization's members from Clerk: [{userId, name, role}], sorted by
    name, or None when Clerk cannot say. Never another organization's list:
    the caller passes the session's own active organization."""
    hit = _MEMBER_CACHE.get(org_id)
    if hit is not None and time.monotonic() - hit[1] < MEMBER_CACHE_S:
        return hit[0]
    settings = get_settings()
    if not settings.clerk_secret_key:
        return None
    people: list[dict] = []
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            offset = 0
            while True:
                r = await client.get(
                    f"{settings.clerk_api_url}/v1/organizations/{org_id}/memberships",
                    params={"limit": 100, "offset": offset},
                    headers={"Authorization": f"Bearer {settings.clerk_secret_key}"},
                )
                if r.status_code != 200:
                    logger.warning("clerk review members -> %d", r.status_code)
                    return None
                data = r.json().get("data") or []
                for m in data:
                    u = m.get("public_user_data") or {}
                    uid = u.get("user_id")
                    if not isinstance(uid, str) or not uid:
                        continue
                    name = " ".join(p for p in (u.get("first_name"), u.get("last_name")) if p)
                    people.append({
                        "userId": uid,
                        "name": _tidy(name or u.get("identifier") or "A member")[:LABEL_MAX],
                        "role": m.get("role") if isinstance(m.get("role"), str) else None,
                    })
                if len(data) < 100:
                    break
                offset += 100
    except Exception:
        logger.exception("clerk review member lookup failed")
        return None
    people.sort(key=lambda p: p["name"].lower())
    _MEMBER_CACHE[org_id] = (people, time.monotonic())
    return people


def reset_member_cache() -> None:
    _MEMBER_CACHE.clear()


class Member:
    def __init__(self, user_id: str, org_id: str, role: str | None, name: str) -> None:
        self.user_id = user_id
        self.org_id = org_id
        self.role = role
        self.name = name
        # No role from the token or Clerk reads as viewer: it can read, never write.
        self.level = map_clerk_role(role) or "viewer"

    @property
    def tenant_key(self) -> str:
        return f"org:{self.org_id}"

    def can(self, need: str) -> bool:
        return RANK[self.level] >= RANK[need]

    @property
    def admin(self) -> bool:
        return self.can("admin")

    def person(self) -> dict:
        return {"userId": self.user_id, "name": self.name}

    def me(self) -> dict:
        return {
            "userId": self.user_id,
            "name": self.name,
            "role": "org:admin" if self.admin else ("org:viewer" if self.level == "viewer" else (self.role or "org:viewer")),
            "level": self.level,
            "tier": tier(self.level),
        }


async def member(claims: Claims, response: Response, db: DbSession) -> Member:
    """FastAPI dep: the caller as a member of their active organization. Refuses
    someone Clerk no longer lists, whatever role their old token names."""
    response.headers.update(NO_STORE)
    org = active_org_id(claims)
    if not org:
        raise _refuse(403, "no_organization", "The review desk needs an active organization on the session")
    role = token_org_role(claims)
    people = await clerk_members(org)
    found = next((p for p in people or [] if p["userId"] == claims["sub"]), None)
    if role is None and found is not None:
        role = found.get("role")
    name = found["name"] if found else UNNAMED
    who = Member(claims["sub"], org, role, name)
    # A viewer is stored in Clerk as org:member (no custom roles on the free
    # plan), so the app's own record decides (org_roles.lower_to_viewer).
    level = await lower_to_viewer(org, claims["sub"], who.level)
    # This process may remember a removed viewer's role for up to a minute.
    if level is None or (level == "viewer" and await left_organization(db, org, claims["sub"])):
        raise _refuse(403, "org_membership_required", "You are no longer a member of this organization.")
    who.level = level
    return who


Who = Annotated[Member, Depends(member)]


def admin_only(who: Member) -> None:
    if not who.admin:
        raise _refuse(403, "admin_only", "Only an organization admin can change this")


def editor_only(who: Member) -> None:
    if not who.can("editor"):
        raise _refuse(403, "role", "Your role in this organization can read the desk but not change it")


async def markup_only(db: AsyncSession, who: Member, key: str) -> None:
    """Editors and admins, or a team leader on a bill of their lists
    (team_roles.py): reviews, offline reviews, annotations, Done marking up.
    A member whose role neither the token nor Clerk gave reads only."""
    if who.can("editor"):
        return
    if who.role is None:
        raise _refuse(403, "role", "Your role in this organization can read the desk but not change it")
    ws = Workspace(
        tenant_key=who.tenant_key, user_id=who.user_id, org_id=who.org_id,
        role="viewer", membership_verified=True,
    )
    await require_markup(db, ws, key)


async def _audit(db: AsyncSession, who: Member, action: str, object_id: str | None = None, **detail: Any) -> None:
    await org_audit.record(
        db, who.tenant_key, who.user_id, action, role=who.level,
        object_type="bill" if action.startswith(("desk.review", "desk.position", "desk.referral", "desk.annotation", "desk.markup")) else "desk",
        object_id=object_id, detail=detail,
    )


# ---------------------------------------------------------------------------
# Parsing (ported from the earlier desk, same limits)
# ---------------------------------------------------------------------------


def _tidy(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _calendar_date(value: Any) -> bool:
    if not isinstance(value, str) or not DATE.match(value):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def bill_id(raw: str) -> str | None:
    """"sb615", "SB 615" and "SB0615" read "SB615"; None when not a bill number."""
    m = BILL.match(raw or "")
    if not m:
        return None
    kind = m.group(1).upper()
    if kind not in BILL_TYPES:
        return None
    return f"{kind}{int(m.group(2))}"


def review_key(session: str, bill: str) -> str | None:
    """"2027R" and "hb1001" read "2027R:HB1001"; None when either part is not valid."""
    b = bill_id(bill)
    return f"{session}:{b}" if SESSION.match(session or "") and b else None


def default_lanes() -> list[dict]:
    return [{"digit": d, "reviewer": {"label": PLACEHOLDER_REVIEWER}} for d in range(10)]


def parse_config(value: Any) -> dict:
    """A config as stored: a session, bill types, ten lanes in digit order."""
    if not isinstance(value, dict):
        raise _bad("config must be an object")
    session = value.get("session")
    if not isinstance(session, str) or not SESSION.match(session):
        raise _bad("bad session")
    types = value.get("billTypes")
    if not isinstance(types, list) or not types:
        raise _bad("bad bill types")
    bill_types: list[str] = []
    for t in types:
        kind = t.upper() if isinstance(t, str) else ""
        if kind not in BILL_TYPES:
            raise _bad("bad bill type")
        if kind not in bill_types:
            bill_types.append(kind)
    lanes_in = value.get("lanes")
    if not isinstance(lanes_in, list) or len(lanes_in) != 10:
        raise _bad("lanes must cover digits 0 to 9")
    lanes: list[dict] = []
    for raw in lanes_in:
        lane = raw if isinstance(raw, dict) else {}
        digit = lane.get("digit")
        if not isinstance(digit, int) or isinstance(digit, bool) or not 0 <= digit <= 9 or any(x["digit"] == digit for x in lanes):
            raise _bad("bad lane digit")
        reviewer = lane.get("reviewer") if isinstance(lane.get("reviewer"), dict) else {}
        label = _tidy(reviewer["label"]) if isinstance(reviewer.get("label"), str) else ""
        if not 1 <= len(label) <= LABEL_MAX:
            raise _bad("bad reviewer label")
        uid = reviewer.get("userId")
        if uid is not None and (not isinstance(uid, str) or not USER_ID.match(uid)):
            raise _bad("bad reviewer user id")
        lanes.append({"digit": digit, "reviewer": {**({"userId": uid} if uid else {}), "label": label}})
    lanes.sort(key=lambda x: x["digit"])
    return {"session": session, "billTypes": bill_types, "lanes": lanes}


def parse_sections(value: Any) -> list[dict]:
    """The section list as an admin saved it: unique slugs, names tidied, order kept."""
    if not isinstance(value, list) or len(value) > SECTIONS_MAX:
        raise _bad(f"sections must be a list of at most {SECTIONS_MAX}")
    out: list[dict] = []
    for raw in value:
        s = raw if isinstance(raw, dict) else {}
        sid = s.get("id")
        if not isinstance(sid, str) or len(sid) > SECTION_ID_MAX or not SECTION_ID.match(sid):
            raise _bad("section id must be a lowercase slug")
        if any(x["id"] == sid for x in out):
            raise _bad("duplicate section id")
        name = _tidy(s["name"]) if isinstance(s.get("name"), str) else ""
        if not 1 <= len(name) <= SECTION_NAME_MAX:
            raise _bad("bad section name")
        out.append({"id": sid, "name": name})
    return out


def parse_picks(value: Any, known: list[str]) -> list[str]:
    """Section ids sent with a write: each in the organization's list, at most forty, each once."""
    if not isinstance(value, list) or len(value) > SECTION_PICKS_MAX:
        raise _bad(f"sections must be a list of at most {SECTION_PICKS_MAX}")
    for sid in value:
        if not isinstance(sid, str) or sid not in known:
            raise _bad("unknown section")
    return list(dict.fromkeys(value))


def merge_review(body: Any, prev: dict | None, known: list[str]) -> dict:
    """The caller's review after a write: fields the write leaves out keep their stored values."""
    b = body if isinstance(body, dict) else {}
    prev = prev or {}
    if "status" in b and b["status"] not in STATUSES:
        raise _bad("bad status")
    if "recommendation" in b and b["recommendation"] not in RECOMMENDATIONS:
        raise _bad("bad recommendation")
    if "note" in b and (not isinstance(b["note"], str) or len(b["note"].strip()) > NOTE_MAX):
        raise _bad("bad note")
    seen = b.get("seenActionAt", ...)
    if seen is not ... and seen is not None and (not isinstance(seen, str) or not SEEN.match(seen)):
        raise _bad("bad seenActionAt")
    if "referKind" in b and b["referKind"] not in REFER_KINDS:
        raise _bad("bad referKind")
    sections = parse_picks(b["sections"], known) if "sections" in b else prev.get("sections")
    return {
        "status": b.get("status") or prev.get("status") or "unread",
        "recommendation": b.get("recommendation") or prev.get("recommendation") or "none",
        "note": b["note"].strip() if isinstance(b.get("note"), str) else prev.get("note", ""),
        "seenActionAt": prev.get("seenActionAt") if seen is ... else seen,
        "sections": sections,
        "referKind": b.get("referKind") or prev.get("referKind"),
    }


def parse_position(body: Any, by: dict, at: str) -> dict | None:
    b = body if isinstance(body, dict) else {}
    if "position" in b and b["position"] is None:
        return None
    if b.get("position") not in POSITIONS:
        raise _bad("bad position")
    basis = b["basis"].strip() if isinstance(b.get("basis"), str) else ""
    if not 1 <= len(basis) <= BASIS_MAX:
        raise _bad("a position needs its basis")
    return {"position": b["position"], "basis": basis, "by": by, "at": at}


def parse_referral(body: Any, known: list[str], by: dict, at: str, prev: dict | None) -> dict | None:
    b = body if isinstance(body, dict) else {}
    if "kind" in b and b["kind"] not in REFER_KINDS:
        raise _bad("bad kind")
    sections = parse_picks(b.get("sections"), known)
    if not sections:
        return None
    respond_by = b.get("respondBy")
    if respond_by is not None and not _calendar_date(respond_by):
        raise _bad("bad respondBy")
    kind = b.get("kind") or (prev or {}).get("kind")
    return {"sections": sections, **({"kind": kind} if kind else {}), "respondBy": respond_by, "by": by, "at": at}


def _count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 2**31


def parse_annotation(body: Any) -> dict:
    b = body if isinstance(body, dict) else {}
    if not _count(b.get("docId")):
        raise _bad("bad annotation version")
    anchors = []
    for k in ("start", "end"):
        a = b.get(k) if isinstance(b.get(k), dict) else {}
        if not _count(a.get("block")) or not _count(a.get("offset")):
            raise _bad("bad annotation anchor")
        anchors.append((a["block"], a["offset"]))
    if anchors[1] < anchors[0]:
        raise _bad("annotation ends before it starts")
    if not isinstance(b.get("quote"), str) or len(b["quote"].strip()) > QUOTE_MAX:
        raise _bad("bad annotation quote")
    comment = b.get("comment", "")
    if not isinstance(comment, str) or len(comment.strip()) > COMMENT_MAX:
        raise _bad("bad annotation comment")
    quote, comment = b["quote"].strip(), comment.strip()
    if not quote and not comment:
        raise _bad("an annotation needs its words or a comment")
    return {"docId": b["docId"], "start": anchors[0], "end": anchors[1], "quote": quote, "comment": comment}


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _now() -> str:
    return _iso(datetime.now(UTC)) or ""


async def _desk(db: AsyncSession, org: str, lock: bool = False) -> dict | None:
    if lock:
        # Serialize first writes too, when SELECT FOR UPDATE has no desk row to lock.
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                         {"key": f"org_review_desks:{org}"})
    row = (
        await db.execute(
            text(
                "SELECT session_code, bill_types, lanes, sections, digit_lanes_enabled FROM org_review_desks WHERE org_id = :o"
                + (" FOR UPDATE" if lock else "")
            ),
            {"o": org},
        )
    ).mappings().first()
    if row is None:
        return None
    return {
        "session": row["session_code"], "billTypes": row["bill_types"], "lanes": row["lanes"],
        "sections": row["sections"], "digit_lanes_enabled": row["digit_lanes_enabled"],
    }


def _default_desk() -> dict:
    return {
        "session": DEFAULT_SESSION, "billTypes": list(DEFAULT_BILL_TYPES), "lanes": default_lanes(),
        "sections": None, "digit_lanes_enabled": False,
    }


async def _save_desk(db: AsyncSession, org: str, desk: dict) -> None:
    await db.execute(
        text(
            """
            INSERT INTO org_review_desks (org_id, session_code, bill_types, lanes, sections, digit_lanes_enabled)
            VALUES (:o, :s, :t, :l, :x, :digits)
            ON CONFLICT (org_id) DO UPDATE SET
                session_code = EXCLUDED.session_code, bill_types = EXCLUDED.bill_types,
                lanes = EXCLUDED.lanes, sections = EXCLUDED.sections,
                digit_lanes_enabled = EXCLUDED.digit_lanes_enabled, updated_at = now()
            """
        ).bindparams(bindparam("t", type_=JSONB), bindparam("l", type_=JSONB), bindparam("x", type_=JSONB)),
        {"o": org, "s": desk["session"], "t": desk["billTypes"], "l": desk["lanes"], "x": desk["sections"],
         "digits": desk["digit_lanes_enabled"]},
    )


def _known(desk: dict | None) -> list[str]:
    return [s["id"] for s in ((desk or {}).get("sections") or [])]


def _entry_out(r: Any, baseline: dict | None = None) -> dict:
    out = {
        "status": r["status"],
        "recommendation": r["recommendation"],
        "note": r["note"],
        "by": {"userId": r["user_id"], "name": r["by_name"]},
        "at": _iso(r["updated_at"]),
        "seenActionAt": r["seen_action_at"],
    }
    if r["sections"] is not None:
        out["sections"] = r["sections"]
    if r["refer_kind"]:
        out["referKind"] = r["refer_kind"]
    if baseline is not None:
        out.update(baseline)
    return out


# Review fields whose change means the member read the bill again; a write of
# only seenActionAt keeps the review's earlier baseline.
SUBSTANCE = ("status", "recommendation", "note", "sections", "referKind")


def parse_baseline(body: Any) -> tuple[Any, int | None]:
    """(version, amendment count) the app says the member reviewed; either may be None."""
    b = body if isinstance(body, dict) else {}
    version = b.get("reviewed_version_id")
    if version is not None and (isinstance(version, bool) or not isinstance(version, (str, int)) or len(str(version)) > 64):
        raise _bad("bad reviewed_version_id")
    count = b.get("reviewed_amendment_count")
    if count is not None and not _count(count):
        raise _bad("bad reviewed_amendment_count")
    return version, count


async def bill_uuids(db: AsyncSession, keys: list[str]) -> dict[str, uuid.UUID]:
    """{"2027R:HB1001": bills.id} for the keys whose bill is in the record."""
    pairs = [k.split(":", 1) for k in dict.fromkeys(keys) if ":" in k]
    if not pairs:
        return {}
    rows = await db.execute(
        text(
            """
            SELECT s.code || ':' || b.bill_id AS key, b.id
            FROM bills b JOIN sessions s ON s.id = b.session_id
            WHERE s.jurisdiction = :j
              AND (s.code, b.bill_id) IN (SELECT * FROM unnest(CAST(:codes AS text[]), CAST(:bills AS text[])))
            """
        ),
        {"j": JURISDICTION, "codes": [p[0] for p in pairs], "bills": [p[1] for p in pairs]},
    )
    return {r.key: r.id for r in rows}


def _annotation_out(r: Any) -> dict:
    return {
        "id": str(r["id"]),
        "docId": r["doc_id"],
        "start": {"block": r["start_block"], "offset": r["start_offset"]},
        "end": {"block": r["end_block"], "offset": r["end_offset"]},
        "quote": r["quote"],
        "comment": r["comment"],
        "by": {"userId": r["user_id"], "name": r["by_name"]},
        "at": _iso(r["created_at"]),
    }


async def _bills(db: AsyncSession, org: str, keys: list[str] | None = None, session: str | None = None) -> dict[str, dict]:
    """Every bill the organization has touched: {key: {reviews, position?, referral?, annotations?}}."""
    where, args = "org_id = :o", {"o": org}
    if keys is not None:
        where += " AND bill_key = ANY(:k)"
        args["k"] = keys
    elif session:
        where += " AND bill_key LIKE :p"
        args["p"] = f"{session}:%"
    out: dict[str, dict] = {}
    slot = lambda k: out.setdefault(k, {"reviews": {}})  # noqa: E731
    entries = (await db.execute(text(f"SELECT * FROM org_review_entries WHERE {where}"), args)).mappings().all()
    uuids = await bill_uuids(db, [r["bill_key"] for r in entries])
    current = await review_baseline.revisions(db, list(uuids.values()))
    still = await review_baseline.existing_versions(db, [r["reviewed_version_id"] for r in entries])
    for r in entries:
        baseline = review_baseline.Baseline(r["reviewed_version_id"], r["reviewed_amendment_count"])
        now = current.get(uuids.get(r["bill_key"]))
        slot(r["bill_key"])["reviews"][r["user_id"]] = _entry_out(
            r, review_baseline.fields(baseline, now, r["reviewed_version_id"] in still)
        )
    bill_rows = (await db.execute(text(f"SELECT * FROM org_review_bills WHERE {where}"), args)).mappings().all()
    done = [r for r in bill_rows if r.get("markup_completed_at") is not None]
    filed_since = await _amendments_since(db, done)
    for r in bill_rows:
        b = slot(r["bill_key"])
        if r["position"] is not None:
            b["position"] = r["position"]
        if r["referral"] is not None:
            b["referral"] = r["referral"]
        if r.get("markup_completed_at") is not None:
            newer = filed_since.get(r["bill_key"], 0)
            b["markup"] = {
                # A new amendment filed after "Done marking up" reopens the bill.
                "done": newer == 0,
                "reopened": newer > 0,
                "newAmendments": newer,
                "completedAt": r["markup_completed_at"].isoformat(),
                "completedBy": r["markup_completed_by"],
            }
    for r in (
        await db.execute(text(f"SELECT * FROM org_review_annotations WHERE {where} ORDER BY created_at, id"), args)
    ).mappings():
        slot(r["bill_key"]).setdefault("annotations", []).append(_annotation_out(r))
    # The desk's read views leave out a bill an operator hid; its rows stay.
    for k in await hidden_refs(db, list(out)):
        out.pop(k, None)
    return out


async def _visible_bill_keys(db: AsyncSession, who: Member) -> set[str] | None:
    """Bills on the watch lists a scoped team leader may read, or None when unrestricted."""
    ws = Workspace(
        tenant_key=who.tenant_key,
        user_id=who.user_id,
        org_id=who.org_id,
        role=who.level,
        membership_verified=who.role is not None,
    )
    visible = await visible_lists(db, ws)
    if visible is None:
        return None
    return await bills_on_lists(db, who.tenant_key, visible)


async def _amendments_since(db: AsyncSession, rows: list) -> dict[str, int]:
    """{bill key: amendments filed after its "Done marking up"}. An amendment
    counts when it was first recorded after the mark, or when the bill now has
    more amendments than it had then."""
    if not rows:
        return {}
    uuids = await bill_uuids(db, [r["bill_key"] for r in rows])
    if not uuids:
        return {}
    counts = {
        r.bill_id: (r.total, r.newer)
        for r in await db.execute(
            text(
                """
                SELECT a.bill_id, count(*) AS total,
                       count(*) FILTER (WHERE a.created_at > m.at) AS newer
                FROM amendments a
                JOIN unnest(CAST(:ids AS uuid[]), CAST(:ats AS timestamptz[])) AS m(bill, at)
                  ON m.bill = a.bill_id
                GROUP BY a.bill_id
                """
            ),
            {
                "ids": [uuids[r["bill_key"]] for r in rows if r["bill_key"] in uuids],
                "ats": [r["markup_completed_at"] for r in rows if r["bill_key"] in uuids],
            },
        )
    }
    out: dict[str, int] = {}
    for r in rows:
        bid = uuids.get(r["bill_key"])
        total, newer = counts.get(bid, (0, 0))
        base = r.get("markup_amendment_count")
        out[r["bill_key"]] = max(newer, total - base if base is not None else 0)
    return out


async def _view(db: AsyncSession, desk: dict | None, bills: dict, who: Member) -> dict:
    d = desk or _default_desk()
    rules = await org_review_routing.list_rules(db, who.tenant_key)
    return {
        "configured": desk is not None,
        "config": {**d, "sections": d["sections"] or []},
        "routing_rules": await org_review_routing.with_counts(db, rules, d, JURISDICTION),
        "bills": bills,
        "me": who.me(),
    }


def _key(session: str, bill: str) -> str:
    key = review_key(session, bill)
    if key is None:
        raise _bad("bad session or bill")
    return key


async def _bill_row(db: AsyncSession, org: str, key: str, lock: bool = True) -> dict:
    await db.execute(
        text("INSERT INTO org_review_bills (org_id, bill_key) VALUES (:o, :k) ON CONFLICT DO NOTHING"),
        {"o": org, "k": key},
    )
    row = (
        await db.execute(
            text("SELECT position, referral FROM org_review_bills WHERE org_id = :o AND bill_key = :k" + (" FOR UPDATE" if lock else "")),
            {"o": org, "k": key},
        )
    ).mappings().first()
    return dict(row) if row else {"position": None, "referral": None}


async def _bill_out(db: AsyncSession, who: Member, key: str) -> dict:
    await db.commit()
    bills = await _bills(db, who.org_id, keys=[key])
    return {"key": key, "bill": bills.get(key, {"reviews": {}}), "me": who.me()}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/org/review")
async def get_desk(who: Who, db: DbSession, session: str | None = None) -> dict:
    if session is not None and not SESSION.match(session):
        raise _bad("bad session")
    desk = await _desk(db, who.org_id)
    bills = await _bills(db, who.org_id, session=session)
    allowed = await _visible_bill_keys(db, who)
    if allowed is not None:
        bills = {k: v for k, v in bills.items() if ref_key(k) in allowed}
    return await _view(db, desk, bills, who)


@router.get(
    "/org/review/actions",
    dependencies=[
        Depends(entitlements.require_feature("reports")),
        Depends(require_report_access),
    ],
)
async def meeting_actions(who: Who, db: DbSession, start: date, end: date) -> dict:
    """Decisions in the selected Central calendar days, including changed and cleared calls.
    Project only adopted actions, never the full audit record or personal review material.
    """
    if not who.can("editor"):
        raise _refuse(403, "role", "Only staff can view organization decisions.")
    if end < start or (end - start).days > 30:
        raise _bad("Choose up to 31 days.")
    rows = (await db.execute(text("""
        SELECT at, action, object_id, detail FROM org_audit_events
        WHERE tenant_key=:tk AND object_type='bill'
          AND action IN ('desk.position.set', 'desk.referral.set')
          AND at >= CAST(:start AS date)::timestamp AT TIME ZONE 'America/Chicago'
          AND at < (CAST(:end AS date) + 1)::timestamp AT TIME ZONE 'America/Chicago'
          AND NOT bill_ref_is_hidden(object_id)
        ORDER BY at, id
    """), {"tk": who.tenant_key, "start": start, "end": end})).mappings()
    actions = []
    for row in rows:
        detail = row["detail"] or {}
        item = {"key": row["object_id"], "at": _iso(row["at"])}
        if row["action"] == "desk.position.set":
            item["position"] = detail.get("position")
        else:
            item.update(sections=detail.get("sections", []), kind=detail.get("kind"),
                        respondBy=detail.get("respondBy"))
        actions.append(item)
    return {"actions": actions}


@router.put("/org/review/config")
async def put_config(who: Who, db: DbSession, body: Annotated[dict, Body()]) -> dict:
    admin_only(who)
    patch = {}
    config = body.get("config", body)
    if not isinstance(config, dict) or ("config" in body and "session" in body):
        raise _bad("bad config")
    if "config" in body and set(config) != {"digit_lanes_enabled"}:
        patch.update(parse_config(config))
    elif "session" in config:
        session = config["session"]
        if not isinstance(session, str) or not SESSION.match(session):
            raise _bad("bad session")
        patch["session"] = session
    enabled = body.get("digit_lanes_enabled", config.get("digit_lanes_enabled", ...))
    if enabled is not ...:
        if not isinstance(enabled, bool):
            raise _bad("digit_lanes_enabled must be a boolean")
        patch["digit_lanes_enabled"] = enabled
    if not patch:
        raise _bad("provide a config, session or digit_lanes_enabled")
    prev = await _desk(db, who.org_id, lock=True) or _default_desk()
    nxt = {**prev, **patch}
    await _save_desk(db, who.org_id, nxt)
    audit_detail = {"digit_lanes_enabled": enabled} if enabled is not ... else {}
    await _audit(db, who, "desk.config.set", session=nxt["session"], **audit_detail)
    await db.commit()
    return await _view(db, nxt, await _bills(db, who.org_id), who)


@router.post("/org/review/routing-rules", status_code=201)
async def post_routing_rule(who: Who, db: DbSession, body: org_review_routing.RoutingRuleInput):
    editor_only(who)
    rule = body.model_dump()
    rule_id = (await db.execute(text("""
        INSERT INTO org_review_routing_rules (tenant_key, match_type, match_value, target_type, target_value, created_by)
        VALUES (:tk, :match_type, :match_value, :target_type, :target_value, :actor)
        ON CONFLICT (tenant_key, match_type, lower(match_value), target_type, lower(target_value))
        DO NOTHING RETURNING id
    """), {**rule, "tk": who.tenant_key, "actor": who.user_id})).scalar_one_or_none()
    if rule_id is None:
        return JSONResponse({"code": "duplicate_routing_rule"}, status_code=409, headers=NO_STORE)
    desk = await _desk(db, who.org_id) or _default_desk()
    created, = await org_review_routing.with_counts(db, [{**rule, "id": rule_id}], desk, JURISDICTION)
    await _audit(db, who, "desk.routing_rule.set", str(rule_id))
    await db.commit()
    return created


@router.delete("/org/review/routing-rules/{rule_id}")
async def delete_routing_rule(rule_id: uuid.UUID, who: Who, db: DbSession) -> dict:
    editor_only(who)
    deleted = await db.execute(text("""
        DELETE FROM org_review_routing_rules WHERE tenant_key = :tk AND id = :id RETURNING id
    """), {"tk": who.tenant_key, "id": rule_id})
    if deleted.scalar_one_or_none() is None:
        raise _refuse(404, "no_routing_rule", "No such routing rule")
    await _audit(db, who, "desk.routing_rule.delete", str(rule_id))
    await db.commit()
    return {"ok": True}


@router.put("/org/review/sections")
async def put_sections(who: Who, db: DbSession, body: Annotated[dict, Body()]) -> dict:
    admin_only(who)
    sections = parse_sections(body.get("sections"))
    prev = await _desk(db, who.org_id, lock=True) or _default_desk()
    nxt = {**prev, "sections": sections}
    await _save_desk(db, who.org_id, nxt)
    await _audit(db, who, "desk.sections.set", sections=len(sections))
    await db.commit()
    return await _view(db, nxt, await _bills(db, who.org_id), who)


@router.get("/org/review/members")
async def get_members(who: Who) -> dict:
    admin_only(who)
    people = await clerk_members(who.org_id)
    if people is None:
        raise _refuse(503, "try_again", "The member list could not be read just now")
    return {"members": [{"userId": p["userId"], "name": p["name"]} for p in people]}


@router.put("/org/review/lanes/{digit}")
async def put_lane(digit: str, who: Who, db: DbSession, body: Annotated[dict, Body()]) -> dict:
    admin_only(who)
    if not re.fullmatch(r"\d", digit):
        raise _bad("bad lane digit")
    uid = body.get("userId", ...)
    if uid is ... or (uid is not None and (not isinstance(uid, str) or not USER_ID.match(uid))):
        raise _bad("choose a member or clear the assignment")
    reviewer: dict = {"label": PLACEHOLDER_REVIEWER}
    if uid is not None:
        people = await clerk_members(who.org_id)
        if people is None:
            raise _refuse(503, "try_again", "The member list could not be read just now")
        chosen = next((p for p in people if p["userId"] == uid), None)
        if chosen is None:
            raise _bad("reviewer must be a current organization member")
        reviewer = {"userId": uid, "label": _tidy(chosen["name"])[:LABEL_MAX]}
    prev = await _desk(db, who.org_id, lock=True) or _default_desk()
    n = int(digit)
    nxt = {**prev, "lanes": [{"digit": n, "reviewer": reviewer} if lane["digit"] == n else lane for lane in prev["lanes"]]}
    await _save_desk(db, who.org_id, nxt)
    await _audit(db, who, "desk.lane.set", digit, reviewer=uid)
    await db.commit()
    return await _view(db, nxt, await _bills(db, who.org_id), who)


@router.put("/org/review/bills/{session}/{bill}/review")
async def put_review(session: str, bill: str, who: Who, db: DbSession, body: Annotated[dict, Body()]) -> dict:
    key = _key(session, bill)
    await markup_only(db, who, key)
    known = _known(await _desk(db, who.org_id))
    prev = (
        await db.execute(
            text("SELECT * FROM org_review_entries WHERE org_id = :o AND bill_key = :k AND user_id = :u FOR UPDATE"),
            {"o": who.org_id, "k": key, "u": who.user_id},
        )
    ).mappings().first()
    prev_d = None
    if prev is not None:
        prev_d = {"status": prev["status"], "recommendation": prev["recommendation"], "note": prev["note"],
                  "seenActionAt": prev["seen_action_at"], "sections": prev["sections"], "referKind": prev["refer_kind"]}
    r = merge_review(body, prev_d, known)
    version_raw, count = parse_baseline(body)
    if prev is not None and version_raw is None and count is None and not any(k in body for k in SUBSTANCE):
        baseline = review_baseline.Baseline(prev["reviewed_version_id"], prev["reviewed_amendment_count"])
    else:
        found = (await bill_uuids(db, [key])).get(key)
        baseline = await review_baseline.snapshot(db, found, version_raw, count)
    await db.execute(
        text(
            """
            INSERT INTO org_review_entries
                (org_id, bill_key, user_id, by_name, status, recommendation, note, sections, refer_kind, seen_action_at,
                 reviewed_version_id, reviewed_amendment_count)
            VALUES (:o, :k, :u, :n, :st, :rec, :note, :sec, :rk, :seen, :rv, :ra)
            ON CONFLICT (org_id, bill_key, user_id) DO UPDATE SET
                -- When Clerk could not name the caller, keep the name already stored.
                by_name = CASE WHEN EXCLUDED.by_name = :fallback THEN org_review_entries.by_name ELSE EXCLUDED.by_name END,
                status = EXCLUDED.status, recommendation = EXCLUDED.recommendation,
                note = EXCLUDED.note, sections = EXCLUDED.sections, refer_kind = EXCLUDED.refer_kind,
                seen_action_at = EXCLUDED.seen_action_at,
                reviewed_version_id = EXCLUDED.reviewed_version_id,
                reviewed_amendment_count = EXCLUDED.reviewed_amendment_count, updated_at = now()
            """
        ).bindparams(bindparam("sec", type_=JSONB)),
        {"o": who.org_id, "k": key, "u": who.user_id, "n": who.name, "st": r["status"], "rec": r["recommendation"],
         "note": r["note"], "sec": r["sections"], "rk": r["referKind"], "seen": r["seenActionAt"], "fallback": UNNAMED,
         "rv": baseline.version_id, "ra": baseline.amendment_count},
    )
    await _audit(db, who, "desk.review.set", key, fields=sorted(k for k in body if isinstance(k, str))[:20])
    return await _bill_out(db, who, key)


@router.put("/org/review/bills/{session}/{bill}/markup")
async def put_markup(session: str, bill: str, who: Who, db: DbSession, body: Annotated[dict, Body()]) -> dict:
    """{done: true} marks the bill "Done marking up" for the organization;
    {done: false} reopens it. A new amendment reopens it by itself (read time).
    Editors, admins and team leaders on a bill of their lists."""
    key = _key(session, bill)
    await markup_only(db, who, key)
    done = body.get("done") if isinstance(body, dict) else None
    if not isinstance(done, bool):
        raise _bad("done must be true or false")
    await _bill_row(db, who.org_id, key)
    uuids = await bill_uuids(db, [key])
    count = None
    if key in uuids:
        count = (
            await db.execute(
                text("SELECT count(*) FROM amendments WHERE bill_id = :b"), {"b": uuids[key]}
            )
        ).scalar_one()
    await db.execute(
        text(
            "UPDATE org_review_bills SET markup_completed_at = CASE WHEN :d THEN now() END, "
            "markup_completed_by = CASE WHEN :d THEN CAST(:u AS text) END, "
            "markup_amendment_count = CASE WHEN :d THEN CAST(:n AS integer) END, updated_at = now() "
            "WHERE org_id = :o AND bill_key = :k"
        ),
        {"d": done, "u": who.user_id, "n": count, "o": who.org_id, "k": key},
    )
    await _audit(db, who, "desk.markup.done" if done else "desk.markup.reopen", key)
    return await _bill_out(db, who, key)


@router.put("/org/review/bills/{session}/{bill}/position")
async def put_position(session: str, bill: str, who: Who, db: DbSession, body: Annotated[dict, Body()]) -> dict:
    admin_only(who)
    key = _key(session, bill)
    position = parse_position(body, who.person(), _now())
    await _bill_row(db, who.org_id, key)
    await db.execute(
        text("UPDATE org_review_bills SET position = :p, updated_at = now() WHERE org_id = :o AND bill_key = :k")
        .bindparams(bindparam("p", type_=JSONB)),
        {"o": who.org_id, "k": key, "p": position},
    )
    await _audit(db, who, "desk.position.set", key, position=(position or {}).get("position"))
    return await _bill_out(db, who, key)


@router.put("/org/review/bills/{session}/{bill}/referral")
async def put_referral(session: str, bill: str, who: Who, db: DbSession, body: Annotated[dict, Body()]) -> dict:
    admin_only(who)
    key = _key(session, bill)
    known = _known(await _desk(db, who.org_id))
    row = await _bill_row(db, who.org_id, key)
    referral = parse_referral(body, known, who.person(), _now(), row.get("referral"))
    await db.execute(
        text("UPDATE org_review_bills SET referral = :r, updated_at = now() WHERE org_id = :o AND bill_key = :k")
        .bindparams(bindparam("r", type_=JSONB)),
        {"o": who.org_id, "k": key, "r": referral},
    )
    await _audit(db, who, "desk.referral.set", key, sections=(referral or {}).get("sections") or [],
                 kind=(referral or {}).get("kind"), respondBy=(referral or {}).get("respondBy"))
    return await _bill_out(db, who, key)


@router.post("/org/review/bills/{session}/{bill}/annotations")
async def post_annotation(session: str, bill: str, who: Who, db: DbSession, body: Annotated[dict, Body()]) -> dict:
    key = _key(session, bill)
    await markup_only(db, who, key)
    a = parse_annotation(body)
    await _bill_row(db, who.org_id, key)  # serializes annotation writes on this bill
    n = (
        await db.execute(
            text("SELECT count(*) FROM org_review_annotations WHERE org_id = :o AND bill_key = :k"),
            {"o": who.org_id, "k": key},
        )
    ).scalar_one()
    if n >= ANNOTATIONS_MAX:
        raise _bad(f"at most {ANNOTATIONS_MAX} annotations on a bill")
    aid = uuid.uuid4()
    await db.execute(
        text(
            """
            INSERT INTO org_review_annotations
                (id, org_id, bill_key, doc_id, start_block, start_offset, end_block, end_offset, quote, comment, user_id, by_name)
            VALUES (:id, :o, :k, :d, :sb, :so, :eb, :eo, :q, :c, :u, :n)
            """
        ),
        {"id": aid, "o": who.org_id, "k": key, "d": a["docId"], "sb": a["start"][0], "so": a["start"][1],
         "eb": a["end"][0], "eo": a["end"][1], "q": a["quote"], "c": a["comment"], "u": who.user_id, "n": who.name},
    )
    await _audit(db, who, "desk.annotation.add", key, annotation=str(aid))
    return await _bill_out(db, who, key)


@router.delete("/org/review/bills/{session}/{bill}/annotations/{annotation_id}")
async def delete_annotation(session: str, bill: str, annotation_id: str, who: Who, db: DbSession) -> dict:
    key = _key(session, bill)
    await markup_only(db, who, key)
    try:
        aid = uuid.UUID(annotation_id)
    except ValueError:
        raise _refuse(404, "no_annotation", "No such annotation") from None
    row = (
        await db.execute(
            text("SELECT user_id FROM org_review_annotations WHERE id = :id AND org_id = :o AND bill_key = :k"),
            {"id": aid, "o": who.org_id, "k": key},
        )
    ).first()
    if row is None:
        raise _refuse(404, "no_annotation", "No such annotation")
    if row[0] != who.user_id and not who.admin:
        raise _refuse(403, "not_author", "Only its author or an admin can remove it")
    await db.execute(text("DELETE FROM org_review_annotations WHERE id = :id AND org_id = :o"), {"id": aid, "o": who.org_id})
    await _audit(db, who, "desk.annotation.delete", key, annotation=str(aid), author=row[0])
    return await _bill_out(db, who, key)


@router.get("/org/review/queue")
async def get_queue(
    who: Who,
    db: DbSession,
    digit: str | None = None,
    session: str | None = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
) -> dict:
    """The desk session's bills of the desk's types whose number ends in a digit,
    with each bill's filed date and latest action, from the record only."""
    d = None if digit in (None, "", "all") else digit
    if d is not None and not re.fullmatch(r"\d", d):
        raise HTTPException(400, detail={"code": "bad_queue", "message": "digit must be 0 to 9"})
    for v in (from_, to):
        if v and not _calendar_date(v):
            raise HTTPException(400, detail={"code": "bad_queue", "message": "from and to are YYYY-MM-DD"})
    if session is not None and not SESSION.match(session):
        raise HTTPException(400, detail={"code": "bad_queue", "message": "bad session"})
    desk = await _desk(db, who.org_id) or _default_desk()
    rules = await org_review_routing.list_rules(db, who.tenant_key)
    sess = session or desk["session"]
    where = [
        "s.code = :s", "s.jurisdiction = :j", f"{org_review_routing.BILL_KIND_SQL} = ANY(:t)",
        "NOT bill_is_hidden(b.id)",
    ]
    args: dict[str, Any] = {"s": sess, "j": JURISDICTION, "t": desk["billTypes"], "lim": QUEUE_MAX}
    if d is not None:
        where.append("b.bill_number % 10 = :d")
        args["d"] = int(d)
    filed = "COALESCE(b.introduced_date, (SELECT min(a.action_date)::date FROM bill_actions a WHERE a.bill_id = b.id))"
    if from_:
        where.append(f"{filed} >= :f")
        args["f"] = date.fromisoformat(from_)
    if to:
        where.append(f"{filed} <= :to")
        args["to"] = date.fromisoformat(to)
    rows = (
        await db.execute(
            text(
                f"""
                SELECT b.bill_id, b.bill_type, b.bill_number, b.chamber, b.title, b.filed_by, b.status, b.disposition,
                       {filed} AS filed_on{org_review_routing.bill_columns(rules)},
                       {SPONSOR_SQL} AS sponsor,
                       la.action_date AS latest_at, la.action_description AS latest_text
                FROM bills b
                JOIN sessions s ON s.id = b.session_id
                {LEAD_SPONSOR_JOIN}
                LEFT JOIN LATERAL (
                    SELECT a.action_date, a.action_description FROM bill_actions a
                    WHERE a.bill_id = b.id ORDER BY a.action_date DESC, a.sequence DESC LIMIT 1
                ) la ON true
                WHERE {' AND '.join(where)}
                ORDER BY {org_review_routing.BILL_KIND_SQL}, b.bill_number
                LIMIT :lim
                """
            ),
            args,
        )
    ).mappings().all()
    bills = [
        {
            "key": f"{sess}:{r['bill_id']}",
            "billId": r["bill_id"],
            "session": sess,
            "number": r["bill_number"],
            "matched_routes": org_review_routing.match_routing_rules(r, rules),
            "chamber": r["chamber"],
            "title": r["title"],
            "sponsor": r["sponsor"],
            "filedOn": r["filed_on"].isoformat() if r["filed_on"] else None,
            "latestAction": {"date": r["latest_at"].date().isoformat(), "text": r["latest_text"] or ""} if r["latest_at"] else None,
            "disposition": r["disposition"],
        }
        for r in rows
    ]
    return {"session": sess, "digit": None if d is None else int(d), "bills": bills}


def section_bills(bills: dict[str, dict], section_id: str) -> list[dict]:
    """One section's bills: those the committee referred to it, then, for bills
    with no referral yet, those a reviewer proposed for it."""
    out: list[dict] = []
    for key, rec in bills.items():
        session, _, bill = key.partition(":")
        reviews = list((rec.get("reviews") or {}).values())
        notes = [{"by": r["by"]["name"], "note": r["note"].strip()} for r in sorted(reviews, key=lambda r: r["at"] or "", reverse=True) if r["note"].strip()]
        pos = rec.get("position")
        position = {"value": pos["position"], "basis": pos["basis"]} if pos else None
        referral = rec.get("referral") or {}
        referred = referral.get("sections") or []
        base = {"key": key, "bill": bill, "session": session, "position": position, "notes": notes}
        if section_id in referred:
            kind = referral.get("kind") or "comment"
            out.append({**base, "status": "referred", "kind": kind, "respondBy": referral.get("respondBy") if kind == "comment" else None})
            continue
        if referred:
            continue
        picks = [r for r in reviews if r["recommendation"] == "refer" and section_id in (r.get("sections") or [])]
        if not picks:
            continue
        kind = "comment" if any((r.get("referKind") or "comment") == "comment" for r in picks) else "information"
        out.append({**base, "status": "proposed", "kind": kind, "respondBy": None})

    def order(b: dict) -> tuple:
        m = re.match(r"([A-Z]+)(\d+)", b["bill"])
        return (b["session"], m.group(1), int(m.group(2))) if m else (b["session"], b["bill"], 0)

    return sorted(out, key=order)


@router.get(
    "/org/review/sections/{section_id}/report", dependencies=[Depends(require_report_access)]
)
async def get_section_report(section_id: str, who: Who, db: DbSession) -> dict:
    """One section's list for its subject expert, with each bill's record. Writes nothing."""
    desk = await _desk(db, who.org_id)
    section = next((s for s in ((desk or {}).get("sections") or []) if s["id"] == section_id), None)
    if section is None:
        raise _refuse(404, "no_section", "No such section")
    bills = await _bills(db, who.org_id)
    allowed = await _visible_bill_keys(db, who)
    if allowed is not None:
        bills = {k: v for k, v in bills.items() if ref_key(k) in allowed}
    listed = section_bills(bills, section_id)
    record: dict[str, dict] = {}
    routes = {}
    if listed:
        rules = await org_review_routing.list_rules(db, who.tenant_key)
        rows = (
            await db.execute(
                text(
                    f"""
                    SELECT s.code || ':' || b.bill_id AS key, b.title, b.status, b.filed_by, b.disposition{org_review_routing.bill_columns(rules)},
                           {SPONSOR_SQL} AS sponsor,
                           la.action_date AS latest_at, la.action_description AS latest_text
                    FROM bills b JOIN sessions s ON s.id = b.session_id
                    {LEAD_SPONSOR_JOIN}
                    LEFT JOIN LATERAL (
                        SELECT a.action_date, a.action_description FROM bill_actions a
                        WHERE a.bill_id = b.id ORDER BY a.action_date DESC, a.sequence DESC LIMIT 1
                    ) la ON true
                    WHERE s.jurisdiction = :j AND s.code || ':' || b.bill_id = ANY(:k)
                      AND NOT bill_is_hidden(b.id)
                    """
                ),
                {"j": JURISDICTION, "k": [b["key"] for b in listed]},
            )
        ).mappings().all()
        for r in rows:
            routes[r["key"]] = org_review_routing.match_routing_rules(r, rules)
            record[r["key"]] = {
                "title": r["title"],
                "sponsor": r["sponsor"],
                "disposition": r["disposition"],
                "latestAction": {"date": r["latest_at"].date().isoformat(), "text": r["latest_text"] or ""} if r["latest_at"] else None,
            }
    return {
        "section": section,
        "preparedAt": _now(),
        "bills": [{**b, "record": record.get(b["key"]), "matched_routes": routes.get(b["key"], [])} for b in listed],
    }
