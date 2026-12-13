"""StateGov alert email delivery.

Immediate changes from accounts, tenant watches and confirmed subscribers are
collected into one digest per address. Due daily/weekly preferences retain their
own windows. Every live path renders the same multipart template.

New watches are baselined by database triggers. Source dates reject old facts
that acquired a fresh outbox timestamp. Recency, opt-in, type, liveness and
address suppression gates remain in force.

Messages and per-event recipient receipts are persisted before the provider
request. Retries reuse immutable content and a Resend idempotency key. Uncertain
batches older than 23 hours are quarantined rather than replayed beyond Resend's
24-hour idempotency window. No historical redispatch is part of this worker.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..action_signals import amendment_refs
from ..alert_policy import POLICY_ROUTED_EVENT_TYPES
from ..amendment_triage import AmendmentTriage, classify_amendment_text
from ..arkleg_links import amendment_pdf_url
from ..config import get_settings
from ..email_links import normalize_email, preferences_url, unsubscribe_url
from ..email_subscribers import CADENCE_OFF, SUBSCRIBER_CADENCES
from ..entitlements import workspace_feature, workspace_parties
from ..vote_tallies import has_vote_tally
from .alert_router_cutover import LEGACY_OWNED_SQL
from .list_alerts import ListAlertGate

logger = logging.getLogger(__name__)

CT = ZoneInfo("America/Chicago")

# Resend caps sends at 5 requests/second; exceeding it returns 429 and the
# event falls back to next-poll retry. Space sends ~4/sec (0.25s apart) to
# stay safely under the cap — matters when a backlog drains (e.g. after a
# key was fixed) or a poll emits a large alert batch.
_RESEND_MIN_INTERVAL_S = 0.25


def _readable_title(value: Any, limit: int = 100) -> str:
    """Normalize source typography without paraphrasing legislative meaning."""
    title = " ".join(_pstr(value).replace("—", ": ").split())
    if title.isupper():
        title = title.title()
        for acronym in ("USA", "UAMS", "UA", "DHS", "DNA", "HIV", "LLC", "API"):
            title = re.sub(r"\b" + acronym.title() + r"\b", acronym, title)
    if len(title) > limit:
        title = title[:limit - 1].rsplit(" ", 1)[0].rstrip(";:,") + "…"
    return title


def _bill_app_url(row: Any) -> str:
    # Live Floor uses Expo routes; the explicit session prevents wrong-year bills.
    session = getattr(row, "session_code", None) or ""
    if not re.fullmatch(r"20\d{2}(?:R|F|S\d+)", session):
        return ""
    return f"{get_settings().web_base_url.rstrip('/')}/bills/{quote(row.bill_number, safe='')}?session={session}"


_LIST_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")


def watchlist_markup_path(bill_key: str, list_id: str) -> str:
    """The in-app path that opens a bill for markup from one watch list."""
    return f"#/bill/{quote(bill_key, safe=':')}?markup=1&from=list:{quote(list_id, safe=':')}"


def _watchlist_markup_url(row: Any) -> str:
    """The absolute "Open & mark up" link of a watchlist_bill_added row, or "".

    Built from the bill the row is joined to and the list id in its payload,
    never from a link stored in the payload.
    """
    session = getattr(row, "session_code", None) or ""
    number = getattr(row, "bill_number", None) or ""
    list_id = _pstr(_payload(row).get("list_id"))
    if not re.fullmatch(r"20\d{2}(?:R|F|S\d+)", session) or not number:
        return ""
    if not _LIST_ID.match(list_id):
        return ""
    base = get_settings().web_base_url.rstrip("/")
    bill_key = quote(f"{session}:{number}", safe=":")
    return f"{base}/?go=/bill/{bill_key}&markup=1&from=list:{quote(list_id, safe=':')}"


def _arkleg_url(bill_id: str, session_code: str) -> str | None:
    """Mirror of apps/web/src/lib/format.ts:arkansasLegislatureBillUrl.

    Biennium = odd-year of the regular session. Returns None if we
    can't build a confident URL (bad session code) so we don't link
    a staffer to a 404.
    """
    if not bill_id or not session_code or len(session_code) < 4:
        return None
    try:
        year = int(session_code[:4])
    except ValueError:
        return None
    biennium = year if year % 2 == 1 else year - 1
    return (
        "https://www.arkleg.state.ar.us/Bills/Detail"
        f"?id={bill_id}&ddBienniumSession={biennium}%2F{session_code}"
    )


def _format_ct(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("UTC"))
    return dt.astimezone(CT).strftime("%b %-d, %Y %-I:%M %p CT")


def _parse_ts(value: Any) -> datetime | None:
    """A payload timestamp (ISO text from JSONB) as an aware datetime, or None."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=CT) if len(value) == 10 else parsed
    except ValueError:
        return None


def _triggering_action(row: Any) -> tuple[str, str] | None:
    """(raw ArkLeg text, CT time) of the action an event is ABOUT, or None.

    For an important_action, and a vote whose roll call matched an action,
    the email shows that action rather than the bill's current status. By the
    time an email goes out the bill may have moved again; the reader needs to
    see what triggered this one.
    """
    if getattr(row, "event_type", None) not in ("important_action", "vote_recorded"):
        return None
    payload = _payload(row)
    raw = _pstr(payload.get("action_description"))
    if not raw:
        return None
    when = _parse_ts(payload.get("action_date")) or _parse_ts(payload.get("vote_date"))
    return raw, _format_ct(when)


def _amendment_label(payload: dict) -> str:
    """'Amendment 2' from an amendment payload, without inventing a number."""
    number = _pstr(payload.get("amendment_number"))
    return f"Amendment {number}" if number else "An amendment"


def _amendment_stage(payload: dict) -> str:
    """Where an amendment stands, in plain words: 'adopted' only when the chamber
    adopted it, else 'filed (pending adoption)' (a committee recommending it is
    not adoption). Rejected and withdrawn say so."""
    status = _pstr(payload.get("amendment_status")).lower()
    if status in ("adopted", "rejected", "withdrawn"):
        return status
    return "filed (pending adoption)"


def _amendment_pdf_link(row: Any) -> str:
    """The ArkLeg PDF of the amendment an event is about, or ""."""
    if getattr(row, "event_type", None) not in ("amendment_filed", "agenda_amendment"):
        return ""
    payload = _payload(row)
    return (
        amendment_pdf_url(
            getattr(row, "bill_number", None),
            getattr(row, "session_code", None),
            _pstr(payload.get("chamber")),
            _pstr(payload.get("amendment_number")),
        )
        or ""
    )


# ── Amendment triage (W79A signal, carried into alerts) ──────────────────
# `amendment_triage.classify_amendment_text` sorts an amendment's extracted
# text into substantive / technical / cosmetic. An alert about ONE identifiable
# amendment carries that level as a "[Substantive]" style tag in its headline
# (so the subject line and the SMS carry it too) and the triage summary as a
# context line. No text, no identifiable amendment, or a classifier failure
# means no tag: the alert goes out exactly as it did before. A level is never
# guessed, and an unknown amendment is never called cosmetic.

_TRIAGE_TAGS: dict[str, str] = {
    "substantive": "[Substantive]",
    "technical": "[Technical]",
    "cosmetic": "[Cosmetic]",
}
_TRIAGE_SUMMARY_MAX = 200

# The amendment text an event is about, for every event in a batch at once.
# `want` is one (bill, chamber letter, number without leading zeros) row per
# distinct amendment the batch names; the join keys mirror the
# (bill_id, chamber, amendment_number) identity ArkLeg numbers amendments by.
_AMENDMENT_TEXTS_SQL = """
    SELECT want.bill_id, want.chamber, want.number, t.text_content
    FROM unnest(CAST(:bill_ids AS uuid[]), CAST(:chambers AS text[]),
                CAST(:numbers AS text[])) AS want(bill_id, chamber, number)
    JOIN amendments a
      ON a.bill_id = want.bill_id
     AND upper(left(btrim(a.chamber), 1)) = want.chamber
     AND ltrim(btrim(a.amendment_number), '0') = want.number
    JOIN amendment_texts t ON t.amendment_id = a.id
    WHERE t.extract_status = 'ok'
      AND length(btrim(t.text_content)) > 0
"""


def _amendment_identity(row: Any) -> tuple[str, str] | None:
    """(chamber letter, number) of the ONE amendment an event is about, or None.

    `amendment_filed` and `agenda_amendment` name it in the payload. An
    `important_action` names it only when it is an adoption whose ArkLeg text
    cites exactly one amendment; "Amendments 1 and 2 adopted" gets no tag,
    because one level cannot honestly stand for two amendments. ArkLeg numbers
    amendments per chamber, so a missing chamber is no identity at all.
    """
    etype = getattr(row, "event_type", None)
    payload = _payload(row)
    if etype in ("amendment_filed", "agenda_amendment"):
        chamber = _pstr(payload.get("chamber")).upper()[:1]
        number = _pstr(payload.get("amendment_number")).lstrip("0")
    elif etype == "important_action" and payload.get("kind") == "amendment_adopted":
        refs = amendment_refs(
            _pstr(payload.get("action_description")), _pstr(payload.get("chamber")) or None
        )
        if len(refs) != 1:
            return None
        chamber, number = (refs[0][0] or "").upper()[:1], refs[0][1].lstrip("0")
    else:
        return None
    if chamber not in ("H", "S") or not number:
        return None
    return chamber, number


def _payload_triage(payload: dict) -> AmendmentTriage | None:
    """A triage an emitter already wrote into the payload, if it is well formed."""
    raw = payload.get("triage")
    if not isinstance(raw, dict):
        return None
    try:
        triage = AmendmentTriage.model_validate(raw)
    except Exception:
        return None
    return triage if triage.level in _TRIAGE_TAGS else None


def _triage_tag(triage: AmendmentTriage | None) -> str:
    """'[Substantive] ' (with its trailing space), or "" without a triage."""
    tag = _TRIAGE_TAGS.get(getattr(triage, "level", None) or "")
    return f"{tag} " if tag else ""


def _triage_summary(triage: AmendmentTriage | None) -> str:
    """The triage summary as one clean line, or "".

    The classifier's own summaries carry no dashes, but a payload-supplied
    triage could; the project writing standard bans em and en dashes in
    alert copy, so they are rewritten rather than trusted.
    """
    if triage is None or not _triage_tag(triage):
        return ""
    line = " ".join(_pstr(triage.summary_line).split())
    line = line.replace("\u2014", "-").replace("\u2013", "-")
    if len(line) > _TRIAGE_SUMMARY_MAX:
        line = line[: _TRIAGE_SUMMARY_MAX - 1].rstrip(" ,;:") + "…"
    return line


async def load_amendment_triage(db: AsyncSession, rows: Any) -> dict[Any, AmendmentTriage]:
    """Triage for every amendment event in a batch, keyed by `alert_events.id`.

    One query for the whole batch, and none when no row names an amendment or
    every amendment row already carries its triage in the payload. Rows that
    share an amendment (one per watcher) share one lookup and one
    classification. Fail safe in every direction: a row with no extracted
    text, a classifier error, or a lookup that fails all mean that row is
    simply absent from the result and renders untagged. The lookup runs in a
    savepoint so a failure there cannot abort the dispatch transaction.
    """
    out: dict[Any, AmendmentTriage] = {}
    wanted: dict[tuple[Any, str, str], list[Any]] = {}
    for row in rows or ():
        if row is None:
            continue
        try:
            identity = _amendment_identity(row)
            if identity is None:
                continue
            event_id = getattr(row, "id", None)
            supplied = _payload_triage(_payload(row))
            if supplied is not None:
                out[event_id] = supplied
                continue
            bill_id = getattr(row, "bill_id", None)
            if bill_id is None or event_id is None:
                continue
            wanted.setdefault((bill_id, *identity), []).append(event_id)
        except Exception:
            logger.exception(
                "notifier: amendment triage skipped, alert_events id=%s", getattr(row, "id", None)
            )
    if not wanted:
        return out
    keys = list(wanted)
    try:
        async with db.begin_nested():
            found = (
                await db.execute(
                    text(_AMENDMENT_TEXTS_SQL),
                    {
                        "bill_ids": [k[0] for k in keys],
                        "chambers": [k[1] for k in keys],
                        "numbers": [k[2] for k in keys],
                    },
                )
            ).all()
    except Exception:
        logger.exception("notifier: amendment text lookup failed; alerts go out untagged")
        return out
    for found_row in found:
        key = (found_row.bill_id, found_row.chamber, found_row.number)
        try:
            triage = classify_amendment_text(found_row.text_content)
        except Exception:
            logger.exception("notifier: amendment triage failed; alert goes out untagged")
            continue
        if triage is None or triage.level not in _TRIAGE_TAGS:
            continue
        for event_id in wanted.get(key, ()):
            out[event_id] = triage
    return out


def _chamber_long(chamber: str | None) -> str:
    if chamber == "H":
        return "House"
    if chamber == "S":
        return "Senate"
    return chamber or ""


def _meeting_when(payload: dict, fallback: str) -> str:
    """A payload's ISO `meeting_date` as CT display text, or `fallback`.

    The single home of the meeting-time format. Every wording helper reads
    the same `meeting_date` field and only disagrees about what to say when
    it can't be parsed — three copies of this parse is three chances for the
    hearing time in a digest to drift from the hearing time in an email.
    """
    meeting_iso = payload.get("meeting_date") or ""
    try:
        meeting_dt = datetime.fromisoformat(str(meeting_iso).replace("Z", "+00:00"))
        return meeting_dt.astimezone(CT).strftime("%a %b %-d · %-I:%M %p CT")
    except Exception:
        return fallback


def _format_meeting_when(payload: dict) -> str:
    """Human meeting time from a payload's ISO `meeting_date`, CT."""
    return _meeting_when(payload, "an upcoming meeting")


def _payload(row: Any) -> dict:
    """A row's JSONB payload as a mapping, or {} when it isn't one.

    JSONB holds whatever was written into it, including a scalar or an array.
    A truthy non-object payload survives `payload or {}` and then raises on
    the first `.get`, which in the digest pass costs the row its delivery for
    a reason no reader could act on. Same defensive posture as `_pstr`.
    """
    payload = getattr(row, "payload", None)
    return payload if isinstance(payload, dict) else {}


def _esc(value: str) -> str:
    """Escape substrate-derived text for an HTML text node.

    `&` first, or a committee named "Budget & Finance" renders as a stray
    entity start and an already-encoded `&lt;` silently decodes — either way
    the email would show text the substrate never said.
    """
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _safe_url(url: Any) -> str:
    """A payload-sourced URL we are willing to put behind a link, or "".

    Escaping a `javascript:` href makes it well-formed, not safe. Only http(s)
    survives; anything else means the link is omitted, which every renderer
    already handles.
    """
    if not isinstance(url, str):
        return ""
    return url if url.lower().startswith(("http://", "https://")) else ""


def _matched_terms(payload: dict) -> list[str]:
    """Watch terms from a payload, defensively.

    A bare `in`/iteration over a non-list JSONB value walks characters, which
    would quote every letter of a term back to the reader as its own match.
    """
    raw = payload.get("matched_terms")
    return [t for t in raw if isinstance(t, str)] if isinstance(raw, list) else []


def _pstr(value: Any) -> str:
    """A payload value as trimmed text, or "" when it isn't usable text.

    JSONB holds whatever was written into it. A numeric or object
    `committee_name` / `document_label` would otherwise raise on `.strip()`
    inside the normalizer, and that exception escapes into the dispatch poll.
    """
    return value.strip() if isinstance(value, str) else ""


def _esc_attr(url: str) -> str:
    """Escape a URL for interpolation into an href attribute.

    `&` first — an ArkLeg bill URL carries a query string, and an unescaped
    ampersand there is what turns a valid deep link into a broken one.
    """
    return (
        url.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# ── Unsubscribe footer + RFC 8058 headers ─────────────────────────────────
# Every email this module sends carries both, in both bodies. Nothing rendered
# below is optional: an alert without a working unsubscribe link is a CAN-SPAM
# violation the moment we charge for it, and the send-side gate in
# `dispatch_pending_alerts` refuses the whole poll rather than ship one.


def _footer_text_lines(recipient: str) -> list[str]:
    """The unsubscribe + preferences lines for a plain-text body.

    Full URLs, not link text: a text/plain part has nowhere to hide an href,
    and a recipient reading the text alternative is exactly the recipient
    least able to work around a missing link.
    """
    return [
        f"Change what you get: {preferences_url(recipient)}",
        f"Unsubscribe: {unsubscribe_url(recipient)}",
    ]


def _footer_html(recipient: str) -> str:
    """The unsubscribe + preferences line for an HTML body."""
    return (
        '<p class="sg-muted" style="font-size: 14px; color: #4B525C; margin: 12px 0 0;">'
        f'<a href="{_esc_attr(preferences_url(recipient))}" style="color: #575D68;display:inline-block;padding:8px 0;">'
        "Change what you get</a>"
        " &nbsp;·&nbsp; "
        f'<a href="{_esc_attr(unsubscribe_url(recipient))}" style="color: #575D68;display:inline-block;padding:8px 0;">'
        "Unsubscribe</a>"
        "</p>"
    )


def _unsubscribe_headers(recipient: str) -> dict[str, str]:
    """RFC 8058 one-click unsubscribe headers for one recipient.

    Gmail and Yahoo require these of bulk senders and will throttle or
    spam-folder mail that omits them, so they are not courtesy, they are
    deliverability. `List-Unsubscribe-Post` is what tells the provider it may
    POST the URL itself without a human ever opening the mail, which is why the
    unsubscribe route's state change lives on POST rather than GET.
    """
    return {
        "List-Unsubscribe": f"<{unsubscribe_url(recipient)}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


# Every headline below separates the subject of the news from the news itself
# with a colon, never an em dash. The project writing standard bans em dashes in
# user-facing copy, and these helpers are the copy: one of them renders into
# every alert email and every digest row we send.


def _bill_event_parts(
    row: Any, event_type: str | None = None, triage: AmendmentTriage | None = None
) -> tuple[str, str, str]:
    """(subject, headline, short_headline) for a BILL-keyed row.

    The single home of the bill branch logic: `_render_email` and the digest
    normalizer both call it, so a digest item's headline can never drift from
    the headline of the same row's per-event email. Bill columns are read
    through getattr so a row that arrives without the bill join still renders.
    `event_type` may be passed explicitly for a row that doesn't carry it.

    `short_headline` is the headline minus its meeting-time tail, for the one
    block that states that time in its own words a line later. It is built here
    rather than trimmed by the caller so the two can't drift either.

    `triage` (see `load_amendment_triage`) puts a "[Substantive]" style tag in
    front of the amendment in all three, for the amendment event types and an
    adopted-amendment action only. It goes FIRST in the news so a clipped
    subject, SMS or push line still carries it.
    """
    bill_number = getattr(row, "bill_number", None) or ""
    chamber = _chamber_long(getattr(row, "chamber", None))
    payload = _payload(row)
    event_type = event_type or getattr(row, "event_type", None) or ""

    if event_type == "status_changed":
        new_disp = payload.get("new_disposition") or "updated"
        if not isinstance(new_disp, str):
            new_disp = str(new_disp)
        label = {
            "enacted": "Enacted",
            "vetoed": "Vetoed",
            "died_in_committee": "Died in committee",
            "died_at_sine_die": "Died at sine die",
            "withdrawn": "Withdrawn",
        }.get(new_disp, new_disp.replace("_", " ").title())
        headline = f"{bill_number}: {label}"
        return f"{bill_number} {chamber} · {label}", headline, headline
    if event_type == "hearing_scheduled":
        when = _meeting_when(payload, "soon")
        return (
            f"{bill_number} {chamber} · Hearing {when}",
            f"{bill_number}: Hearing scheduled {when}",
            f"{bill_number}: Hearing scheduled",
        )
    if event_type == "vote_recorded":
        vote_chamber = _chamber_long(payload.get("chamber")) or chamber
        yeas = payload.get("yeas")
        nays = payload.get("nays")
        # Lobbyist panel ask: "subject line carries triage info." Tally
        # in the subject so triage doesn't require opening the email. A
        # payload missing either side gets no tally at all rather than
        # "Vote None-None" or an invented 0-0 (bools are not counts either).
        # `result` is read off the matching ArkLeg action by the emitter, never
        # guessed from the tally (vote thresholds differ by bill).
        result = payload.get("result")
        verb = result if result in ("passed", "failed") else ""
        if has_vote_tally(yeas, nays):
            if verb:
                headline = f"{bill_number}: {vote_chamber} vote {verb} {yeas}-{nays}"
                subject = f"{bill_number} {vote_chamber} · Vote {verb} {yeas}-{nays}"
                return subject, headline, headline
            headline = f"{bill_number}: {vote_chamber} vote {yeas}-{nays}"
            return (
                f"{bill_number} {vote_chamber} · Vote {yeas}-{nays}",
                headline,
                headline,
            )
        if verb:
            headline = f"{bill_number}: {vote_chamber} vote {verb}"
            return f"{bill_number} {vote_chamber} · Vote {verb}", headline, headline
        headline = f"{bill_number}: {vote_chamber} vote recorded"
        return f"{bill_number} {vote_chamber} · Vote recorded", headline, headline
    if event_type == "fiscal_impact_posted":
        agency = _pstr(payload.get("agency"))
        headline = f"{bill_number}: fiscal impact statement posted"
        if agency:
            headline += f" by {agency}"
        summary = _pstr(payload.get("cost_summary"))
        return headline, f"{headline} · {summary}" if summary else headline, headline
    if event_type == "important_action":
        label = _pstr(payload.get("label")) or "New action"
        if payload.get("kind") == "amendment_adopted":
            label = f"{_triage_tag(triage)}{label}"
        headline = f"{bill_number}: {label}"
        return f"{bill_number} {chamber} · {label}", headline, headline
    if event_type == "amendment_filed":
        amd_label = f"{_triage_tag(triage)}{_amendment_label(payload)}"
        stage = _amendment_stage(payload)
        headline = f"{bill_number}: {amd_label} {stage}"
        return f"{bill_number} {chamber} · {amd_label} {stage}", headline, headline
    if event_type == "topic_match":
        terms_str = _terms_str(_matched_terms(payload))
        headline = f"{bill_number}: new filing matching {terms_str}"
        return (
            f"{bill_number} {chamber} · New filing matches {terms_str}",
            headline,
            headline,
        )
    if event_type == "agenda_amendment":
        when = _meeting_when(payload, "an upcoming hearing")
        amd_label = f"{_triage_tag(triage)}{_amendment_label(payload)}"
        stage = _amendment_stage(payload)
        return (
            f"{bill_number} {chamber} · {amd_label} before hearing {when}",
            f"{bill_number}: {amd_label} {stage} ahead of hearing {when}",
            f"{bill_number}: {amd_label} {stage} ahead of the hearing",
        )
    if event_type == "agenda_changed":
        verb = {"added": "Added to agenda", "removed": "Removed from agenda"}.get(
            payload.get("change"), "Agenda changed")
        # B-07: the agenda PDF's deferred list. Only an explicit true counts.
        if payload.get("change") == "added" and payload.get("pulled_from_deferred") is True:
            verb = "Pulled from deferred list onto agenda"
        elif payload.get("change") == "removed" and payload.get("is_deferred") is True:
            verb = "Moved to deferred list"
        headline = f"{bill_number}: {verb}"
        return headline, headline, headline
    if event_type == "recommended_for_study":
        headline = f"{bill_number}: recommended for study in the interim"
        return (
            f"{bill_number} {chamber} · Recommended for study in the interim",
            headline,
            headline,
        )
    if event_type == "watchlist_bill_added":
        list_name = _readable_title(payload.get("list_name"), 80) or "a watch list"
        headline = f"{bill_number}: added to {list_name}"
        return f"{bill_number} added to {list_name} · StateGov", headline, headline
    if event_type == "new_bill_filed":
        headline = f"{bill_number}: new bill filed"
        return f"{bill_number} {chamber} · New bill filed", headline, headline
    headline = f"{bill_number}: {event_type.replace('_', ' ').capitalize()}"
    return headline, headline, headline


def _committee_agenda_parts(
    row: Any, event_type: str | None = None
) -> tuple[str, str, str]:
    """(subject, headline, short_headline) for a COMMITTEE-keyed agenda row."""
    payload = _payload(row)
    committee = _pstr(payload.get("committee_name")) or "A committee"
    when = _format_meeting_when(payload)
    if (event_type or getattr(row, "event_type", None)) == "agenda_revised":
        return (
            f"{committee} revised its agenda for {when}",
            f"{committee}: agenda revised for {when}",
            f"{committee}: agenda revised",
        )
    return (
        f"{committee} posted an agenda for {when}",
        f"{committee}: agenda posted for {when}",
        f"{committee}: agenda posted",
    )


def _meeting_document_parts(
    row: Any, event_type: str | None = None
) -> tuple[str, str, str]:
    """(subject, headline, short_headline) for a MEETING-keyed document row."""
    payload = _payload(row)
    event_type = event_type or getattr(row, "event_type", None) or ""
    committee = _pstr(payload.get("committee_name")) or "Committee"
    label = _pstr(payload.get("document_label")) or "a document"
    raw_docs = payload.get("documents")
    doc_count = (
        len([d for d in raw_docs if isinstance(d, dict) and (d.get("label") or d.get("url"))])
        if isinstance(raw_docs, list)
        else 0
    )

    when = _meeting_when(payload, "")
    when_part = f" (hearing {when})" if when else ""

    if doc_count > 1 and event_type in ("document_added", "document_removed"):
        head, short_head = _multi_document_parts(event_type, committee, doc_count, when, [])
        verb = "new documents" if event_type == "document_added" else "documents removed"
        return (
            f"{committee} · {doc_count} {verb}",
            head,
            short_head,
        )

    if event_type == "document_added":
        return (
            f"{committee} · New document: {label}",
            f"New document posted for {committee}{when_part}",
            f"New document posted for {committee}",
        )
    if event_type == "document_removed":
        return (
            f"{committee} · Document removed: {label}",
            f"Document removed from {committee}{when_part}",
            f"Document removed from {committee}",
        )
    if event_type == "document_revised":
        return (
            f"{committee} · Document updated: {label}",
            f"A document was re-posted with changes for {committee}{when_part}",
            f"A document was re-posted with changes for {committee}",
        )
    if event_type == "topic_match":  # document-sourced topic_match
        terms_str = _terms_str(_matched_terms(payload))
        return (
            f"{committee} · Document matches {terms_str}",
            f"A hearing document matches {terms_str}: {committee}{when_part}",
            f"A hearing document matches {terms_str}: {committee}",
        )
    return (
        f"{committee} · {event_type}",
        f"{committee}: {event_type}{when_part}",
        f"{committee}: {event_type}",
    )


def _multi_document_parts(
    event_type: str, committee: str, count: int, when: str, terms: list[str]
) -> tuple[str, str]:
    """(headline, short_headline) for SEVERAL documents on one meeting.

    A hearing that posts five exhibits emits five rows, and rendering them as
    five items fragments one event into five identical-looking lines. The
    merged item says it once, with the count, and lists the documents under it.
    Same colon-and-parenthesis shape as `_meeting_document_parts`, because it
    is the same news at a different multiplicity.
    """
    when_part = f" (hearing {when})" if when else ""
    if event_type == "document_added":
        head = f"{count} new documents posted for {committee}"
    elif event_type == "document_removed":
        head = f"{count} documents removed from {committee}"
    elif event_type == "document_revised":
        head = f"{count} documents re-posted with changes for {committee}"
    elif event_type == "topic_match":
        head = f"{count} hearing documents match {_terms_str(terms)}: {committee}"
    else:
        head = f"{count} document updates for {committee}"
    return f"{head}{when_part}", head


def _bill_event_wording(row: Any, event_type: str | None = None) -> tuple[str, str]:
    """(subject, headline) for a BILL-keyed row. See `_bill_event_parts`."""
    subject, headline, _ = _bill_event_parts(row, event_type)
    return subject, headline


def _committee_agenda_wording(row: Any, event_type: str | None = None) -> tuple[str, str]:
    """(subject, headline) for a COMMITTEE-keyed interim agenda row."""
    subject, headline, _ = _committee_agenda_parts(row, event_type)
    return subject, headline


def _meeting_document_wording(row: Any, event_type: str | None = None) -> tuple[str, str]:
    """(subject, headline) for a MEETING-keyed document row (bill_id NULL)."""
    subject, headline, _ = _meeting_document_parts(row, event_type)
    return subject, headline


def _render_committee_agenda_email(row: Any, recipient: str) -> tuple[str, str, str]:
    return _render_email(row, recipient)


def _render_email(row: Any, recipient: str) -> tuple[str, str, str]:
    """Use the same branded, multipart rendering for one alert or a poll digest."""
    rendered = _render_digest([_digest_item(row)], recipient)
    assert rendered is not None
    return rendered


def _render_meeting_email(row: Any, recipient: str) -> tuple[str, str, str]:
    return _render_email(row, recipient)


async def _send_via_resend(
    api_key: str,
    from_addr: str,
    from_name: str,
    to: str,
    subject: str,
    html: str,
    text_body: str,
    *,
    headers: dict[str, str] | None = None,
    idempotency_key: str | None = None,
) -> bool:
    """POST one email to Resend. `headers` rides the API's documented custom
    `headers` object, which is how the RFC 8058 `List-Unsubscribe` /
    `List-Unsubscribe-Post` pair reaches the wire.

    Keyword-only and defaulted so the ops-alarm caller in
    `workers/legiscan_usage.py` is unaffected: an internal budget alarm to our
    own address is not bulk commercial mail and has nothing to unsubscribe
    from. Every ALERT send goes through `_send_alert_email` below instead,
    which always supplies them.
    """
    payload = {
        "from": f"{from_name} <{from_addr}>",
        "to": [to],
        "subject": subject,
        "html": html,
        "text": text_body,
    }
    if headers:
        payload["headers"] = headers
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    **({"Idempotency-Key": idempotency_key} if idempotency_key else {}),
                },
                json=payload,
            )
        if r.status_code >= 300:
            logger.warning("resend %d: %s", r.status_code, r.text[:300])
            return False
        return True
    except Exception:
        logger.exception("resend send failed")
        return False


def _alert_email_only_to_set(settings: Any) -> frozenset[str]:
    """Optional ALERT_EMAIL_ONLY_TO allowlist as lowercased addresses."""
    raw = getattr(settings, "alert_email_only_to", "") or ""
    return frozenset(
        normalize_email(addr)
        for addr in raw.split(",")
        if addr.strip()
    )


def _alert_email_allowed(settings: Any, email: str) -> bool:
    """True when ALERT_EMAIL_ONLY_TO is unset or contains `email`."""
    allow = _alert_email_only_to_set(settings)
    if not allow:
        return True
    return normalize_email(email) in allow


async def _send_alert_email(
    settings: Any, to: str, subject: str, html: str, text_body: str,
    *, idempotency_key: str | None = None,
) -> bool:
    """The ONE send path for alert mail.

    Every pass routes through here so a new pass cannot ship an alert without
    the one-click headers. The Resend credentials come from settings in one
    place too, which is why the five call sites below no longer repeat them.
    """
    if not _alert_email_allowed(settings, to):
        logger.info("notifier: held alert email to %s (not on ALERT_EMAIL_ONLY_TO)", to)
        return False
    return await _send_via_resend(
        settings.resend_api_key,
        settings.resend_from_email,
        "StateGov",
        to,
        subject,
        html,
        text_body,
        headers=_unsubscribe_headers(to),
        **({"idempotency_key": idempotency_key} if idempotency_key else {}),
    )


# ── Suppression (unsubscribe), enforced at SEND time ──────────────────────
# `email_suppressions` is keyed on the ADDRESS, because literal
# `tenant_watch_settings.notify_emails` recipients have no user row to carry an
# `email_enabled` flag, and they are precisely the people who until now had no
# way to leave by any path. See models.EmailSuppression.
#
# Enforcement is at SEND time, never sync time, matching the existing
# `email_enabled` / NULL-address gates: a suppression that landed after a row
# was queued still stops that row's mail.
#
# Interaction with the retirement horizon (`_retention_hours` /
# `_retire_stale_events`): none, deliberately. That horizon is derived from the
# non-immediate values in `users.email_event_cadences` (for accounts with
# `email_enabled = true`), plus `tenant_watch_settings.notify_cadence`, plus the
# non-immediate values in `email_subscribers.event_cadences`. Suppressing a USER
# mirrors
# `email_enabled = false`, which drops them out of the horizon and out of the
# sweep's ceiling-spare, exactly the behaviour already documented for turning
# email off, and for the same reason (a disabled account has no email path, so
# holding its backlog open for two weeks only bloats the outbox). Suppressing a
# LITERAL tenant address changes nothing there at all, since cadence is a
# property of the tenant, not of one recipient. So neither guard needed a
# change, and neither got one.

# Null-safe on both sides: the address column is nullable on `users`, and a row
# written in mixed case still matches a lowercased suppression key.
_NOT_SUPPRESSED_SQL = (
    "NOT EXISTS ("
    "  SELECT 1 FROM email_suppressions es "
    "  WHERE lower(es.email) = lower({col})"
    ")"
)

# Hot Bills (P1 B-12, Track 1): an amendment on a bill the account pinned as a
# Hot Bill is mailed right away even when the account takes amendments as a
# daily or weekly digest. Pinning is the account holder saying "this one now".
# A cadence of `off` still sends nothing, `immediate` is unchanged, and every
# other bill keeps the account's cadence. The notification router applies the
# same rule per channel (notification_router.HOT_BILL_IMMEDIATE_TYPES).
HOT_BILL_IMMEDIATE_TYPES = ("amendment_filed", "agenda_amendment")

# The account pinned the event's bill as a Hot Bill in its personal workspace
# (user_hot_bills.tenant_key NULL; an alert on `e.user_id` is personal). The pin
# key is compared without a `bill:` prefix or case, like
# notification_router.hot_bill_key.
_HOT_BILL_SQL = (
    "EXISTS ("
    "  SELECT 1 FROM user_hot_bills h"
    "  WHERE h.user_id = e.user_id AND h.tenant_key IS NULL"
    "    AND upper(regexp_replace(btrim(h.bill_ref), '^bill:', '', 'i'))"
    "        = upper(s.code || ':' || b.bill_id)"
    ")"
)


async def _drop_suppressed(db: AsyncSession, emails: list[str]) -> list[str]:
    """`emails` minus every address that has unsubscribed, order preserved.

    Normalizes on the way in so a caller holding a mixed-case address can't
    miss a lowercased suppression row. One query for the whole list rather than
    one per address: the tenant passes call this behind a per-(tenant,
    event_type) cache, and a fan-out to a twenty-address notify list should not
    cost twenty round trips.
    """
    normalized = [normalize_email(e) for e in emails if e and e.strip()]
    if not normalized:
        return []
    suppressed = set(
        (
            await db.execute(
                text(
                    "SELECT lower(email) FROM email_suppressions "
                    "WHERE lower(email) = ANY(:emails)"
                ),
                {"emails": normalized},
            )
        )
        .scalars()
        .all()
    )
    return [e for e in normalized if e not in suppressed]


async def is_suppressed(db: AsyncSession, email: str) -> bool:
    """Whether one address has unsubscribed. Used by the send-time gates that
    aren't a bulk fan-out (notably `POST /api/me/test-alert`, which must not be
    an escape hatch around unsubscribe)."""
    return not await _drop_suppressed(db, [email])


# Event types that warrant an email to a watcher. The raw bill-action
# firehose (`action_added`) and `version_added` are deliberately EXCLUDED:
# bills average ~12 actions, most of them routine clerk bookkeeping
# ("REPORTED CORRECTLY ENGROSSED", "TO BE ENROLLED"). They stay in
# alert_events as bill history but never push. The meaningful moments are
# their own derived event types, listed here.
#
# vote_recorded is included: it fires per ROLL CALL (a yeas/nays summary),
# not per legislator, and a bill averages ~2 roll calls spread over ~10 days
# (committee -> House -> Senate), so it isn't rapid-fire. The only cluster is
# the rare same-day multi-roll-call bill (historically ≤3/day) — if that ever
# reads as noisy, batch same-day votes per bill into one digest.
EMAILABLE_EVENT_TYPES = (
    "status_changed",
    "hearing_scheduled",
    "amendment_filed",
    "agenda_changed",
    "agenda_amendment",
    "vote_recorded",
    # One individual bill action worth an email: a failed or expunged vote, a
    # re-referral, rules suspended, an amendment adopted, engrossment, the
    # calendar, a withdrawal (action_signals.classify_important_action). Only
    # emitted when IMPORTANT_ACTION_ALERTS_ENABLED is on; every other action
    # stays in the action_added history.
    "important_action",
    "fiscal_impact_posted",
    # Tenant-only (watch subscriptions): a NEW filing matched a watchlist's
    # terms — the proactive headline. Emitted only for bills first seen after
    # the subscription existed, so it can never replay a backlog.
    "topic_match",
    # Interim intelligence feed (tenant-only). agenda_published / agenda_revised
    # are COMMITTEE-keyed (bill_id NULL) — the tenant fan-out pass LEFT JOINs
    # bills and admits them explicitly. recommended_for_study is bill-keyed and
    # rides the normal bill join; it is deliberately NOT live-only because the
    # bill it fires on is always in a terminal disposition.
    "agenda_published",
    "agenda_revised",
    "recommended_for_study",
    # Wave 106Q, both policy-routed (alert_policy.POLICY_ROUTED_EVENT_TYPES):
    # emailable, but never by the passes in this module. Who hears about them
    # is the alert policy's call, not a follow's, so they leave only through
    # the notification ledger (workers/notification_router.py).
    # watchlist_bill_added: a teammate put a bill on an organization watch list.
    # new_bill_filed: a bill was filed. Opt-in only, off in every default.
    "watchlist_bill_added",
    "new_bill_filed",
)

# The committee-keyed interim agenda types — carried by the tenant fan-out even
# though they have no bill_id. Kept as a named set so the fan-out relaxation and
# the render dispatch stay in lockstep.
COMMITTEE_KEYED_EVENT_TYPES = (
    "agenda_published",
    "agenda_revised",
)

# Meeting-keyed emailables (bill_id NULL, committee_id set): hearing/committee
# follower events. Dispatched by the meeting-events tenant pass below — the
# two bill-keyed passes require bill_id and never see these. topic_match
# appears in BOTH lists: bill-keyed topic matches ride the bill pass,
# document-sourced ones (payload.source='meeting_document') ride this one.
MEETING_EMAILABLE_EVENT_TYPES = (
    "document_added",
    "document_removed",
    "document_revised",
    "topic_match",
)

# Emailable events that only make sense while a bill is still moving. On a bill
# in a terminal disposition these are always backfill artifacts (e.g. a stale
# amendment re-detected when a user first tracks a long-dead bill), so the
# notifier suppresses them — see gate 5 in dispatch_pending_alerts. The death/
# enactment notice (status_changed) and a final passage vote (vote_recorded)
# are deliberately NOT here: they're legitimate at the terminal transition.
LIVE_ONLY_EVENT_TYPES = (
    "hearing_scheduled",
    "amendment_filed",
    "agenda_changed",
    "agenda_amendment",
)

# topic_match ("a new filing matched your watch terms") is delivered as a
# batched DIGEST — one email per recipient per poll-batch — not one email per
# filing. A day's new-filing burst would otherwise fan out dozens of
# near-identical alerts (the 2026-07-06 flood: 83 topic_match in a single day).
# The three per-event passes below therefore EXCLUDE topic_match;
# The immediate collector batches it with other changes. These separate type
# lists remain only to express the cadence query row shapes. (topic_match stays in EMAILABLE_EVENT_TYPES — it IS
# emailable, just via the digest — so the allowlist guard test is unchanged.)
_PER_EVENT_EMAILABLE = tuple(
    t
    for t in EMAILABLE_EVENT_TYPES
    if t != "topic_match" and t not in POLICY_ROUTED_EVENT_TYPES
)
_MEETING_PER_EVENT_EMAILABLE = tuple(
    t for t in MEETING_EMAILABLE_EVENT_TYPES if t != "topic_match"
)


# Every event type a subscriber may opt into, i.e. every key a cadence map may
# carry (users.email_event_cadences, email_subscribers.event_cadences) and every
# entry a tenant allowlist may list (tenant_watch_settings.notify_event_types).
# It is the union of the two emailable allowlists — narrowing is strictly
# additive,
# so nothing outside those lists can be turned ON by a preference, and the
# clerk firehose (action_added / version_added) stays permanently excluded.
SUBSCRIBABLE_EVENT_TYPES = tuple(
    sorted(set(EMAILABLE_EVENT_TYPES) | set(MEETING_EMAILABLE_EVENT_TYPES))
)

# What the passes in THIS module may mail: everything subscribable except the
# policy-routed types. Those are valid cadence-map keys (the personal
# workspace's email choice is mirrored there), but a row of theirs is never
# selected here, so the legacy map alone can never send one.
_LEGACY_PASS_EVENT_TYPES = tuple(
    t for t in SUBSCRIBABLE_EVENT_TYPES if t not in POLICY_ROUTED_EVENT_TYPES
)
_LEGACY_PASS_EMAILABLE = tuple(
    t for t in EMAILABLE_EVENT_TYPES if t not in POLICY_ROUTED_EVENT_TYPES
)


# A digest groups items by WHAT CHANGED, not by arrival order — a reader scans
# categories, not a timeline. Every SUBSCRIBABLE_EVENT_TYPES value maps here
# (guarded by a test); anything unmapped falls into DIGEST_OTHER_GROUP rather
# than being silently dropped from a subscriber's digest.
DIGEST_GROUPS = {
    "status_changed": "Status changes",
    "important_action": "Floor and committee actions",
    "vote_recorded": "Votes",
    "hearing_scheduled": "Hearings & agendas",
    "agenda_published": "Hearings & agendas",
    "agenda_revised": "Hearings & agendas",
    "agenda_changed": "Hearings & agendas",
    "recommended_for_study": "Hearings & agendas",
    "amendment_filed": "Amendments",
    "agenda_amendment": "Amendments",
    "document_added": "Documents",
    "document_removed": "Documents",
    "document_revised": "Documents",
    "fiscal_impact_posted": "Documents",
    "topic_match": "Watch-term matches",
    "watchlist_bill_added": "Watch list additions",
    "new_bill_filed": "New bills filed",
}

DIGEST_OTHER_GROUP = "Other updates"

# Fixed display order, independent of arrival order. Empty groups are omitted.
DIGEST_GROUP_ORDER = (
    "Status changes",
    "Floor and committee actions",
    "Votes",
    "Hearings & agendas",
    "Amendments",
    "Documents",
    "Watch-term matches",
    "Watch list additions",
    "New bills filed",
    DIGEST_OTHER_GROUP,
)


# An operator-hidden bill (`hide_bill`, visibility.py) sends no email of any
# kind. Its rows stay undispatched and outside every drain and "anything
# left?" check, so a hidden bill never holds a cadence clock open; if the
# overlay is revoked inside the retention window they send as normal.
_NOT_HIDDEN_SQL = "(e.bill_id IS NULL OR NOT bill_is_hidden(e.bill_id))"


class _BillMuteGate:
    """One-tap per-bill mutes (`org_bill_alert_mutes`) for the notifier.

    A mute is one person's, in one workspace: the organization's
    (`org:<id>`) for a watch-list alert, their personal one (`user:<clerk>`)
    for an alert on a bill they track themselves. Answers the lowercased
    addresses of the people who muted this row's bill there, cached per
    (workspace, bill) for one dispatch pass."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], set[str]] = {}

    async def muted_emails(
        self, db: AsyncSession, tenant_key: str | None, row: Any
    ) -> set[str]:
        session_code = getattr(row, "session_code", None)
        bill_number = getattr(row, "bill_number", None)
        if not tenant_key or not session_code or not bill_number:
            return set()
        key = (tenant_key, f"{session_code}:{bill_number}".upper())
        if key not in self._cache:
            rows = await db.execute(
                text(
                    "SELECT lower(u.email) FROM org_bill_alert_mutes m "
                    "JOIN users u ON u.clerk_user_id = m.user_id "
                    "WHERE m.tenant_key = :tk AND upper(m.bill_key) = :k "
                    "AND u.email IS NOT NULL"
                ),
                {"tk": key[0], "k": key[1]},
            )
            self._cache[key] = {r[0].strip() for r in rows if r[0]}
        return self._cache[key]

    async def user_muted(self, db: AsyncSession, clerk_user_id: str | None, row: Any) -> bool:
        """Whether a person muted this bill in their personal workspace."""
        if not clerk_user_id:
            return False
        return bool(await self.muted_emails(db, f"user:{clerk_user_id}", row))

    async def drop_muted(
        self, db: AsyncSession, tenant_key: str | None, row: Any, recipients: list[str]
    ) -> list[str]:
        muted = await self.muted_emails(db, tenant_key, row)
        if not muted:
            return recipients
        return [r for r in recipients if (r or "").strip().lower() not in muted]


class _EmailPlanGate:
    """Per-pass answers to "does the plan behind this mail include email alerts".

    A row addressed to one account (`users` row) checks that person's own plan;
    a tenant's notify list checks the workspace that owns it (`org:<id>` the
    organization, `user:<id>` the person). True, False, or None when the plan
    lookup did not answer: the row is then left for the next poll, neither sent
    nor retired. Email-only subscribers, and a tenant key naming no organization
    or person (an integration's own tenant id), are not on a plan.
    """

    def __init__(self) -> None:
        self._known: dict[tuple[str | None, str | None], bool | None] = {}

    async def allows(self, tenant_key: str | None, clerk_user_id: str | None) -> bool | None:
        parties = workspace_parties(tenant_key, clerk_user_id)
        if parties not in self._known:
            self._known[parties] = await workspace_feature(
                tenant_key, clerk_user_id, "alerts_email"
            )
        return self._known[parties]


def _type_allowed(allowlist: Any, event_type: str) -> bool:
    """Null-permissive event-type check — NULL means "all types" (the default,
    and today's behavior). An empty list really does mean "none"."""
    if allowlist is None:
        return True
    # Defensive: a non-array JSONB value (hand-written row, bad migration)
    # would otherwise make `in` a substring test and silently over-match.
    # The column CHECK constraint enforces arrays; this covers the rest.
    if not isinstance(allowlist, list):
        return False
    return event_type in allowlist


# Note on the SQL form of this check below and in the dispatch passes: the
# predicate is always null-permissive so an unset preference keeps everything
# on, and it uses jsonb_exists() rather than the `?` operator — `?` collides
# with driver parameter markers in raw text() SQL.
async def _resolve_tenant_recipients(
    db: AsyncSession,
    notify_emails: Any,
    notify_clerk_user_ids: Any,
    notify_event_types: Any,
    event_type: str,
) -> list[str]:
    """Resolve a tenant's synced notify settings to opted-in email addresses
    for ONE event type.

    Literal notify_emails plus any clerk ids that map to a substrate account
    with email_enabled AND a non-null address (opt-in enforced at SEND time,
    not sync time). Deduped + lowercased + sorted for a stable order.

    Unsubscribed addresses are dropped LAST, after the type narrowing and after
    the clerk resolution, so the drop applies to literal recipients and
    account-backed ones alike. This is the only place a literal tenant address
    can be honoured, because it has no user row and `email_enabled` can never speak
    for it. A row whose recipients are all suppressed therefore resolves to
    zero recipients and takes the existing retire-and-stamp path, exactly as a
    fully type-filtered row already does. No caller had to change.

    Event-type narrowing applies on two levels: the tenant's own allowlist
    (which zeroes every recipient, literal addresses included — they have no
    user row of their own to consult), and each clerk-resolved user's
    personal allowlist. Filtering here rather than in the callers' WHERE
    clauses is deliberate: a fully-filtered tenant row then resolves to zero
    recipients and takes the existing retire-and-stamp path instead of
    lingering undispatched.
    """
    if not _type_allowed(notify_event_types, event_type):
        return []
    emails: list[str] = [
        e for e in (notify_emails or []) if isinstance(e, str) and e.strip()
    ]
    clerk_ids = [
        c for c in (notify_clerk_user_ids or []) if isinstance(c, str) and c.strip()
    ]
    if clerk_ids:
        resolved = (
            await db.execute(
                text(
                    # The member's own per-type preference, read out of the
                    # cadence map. Only its OFF-ness is consulted here: the
                    # TENANT's cadence decides when this fan-out leaves, so a
                    # member who is `weekly` on this type still receives the
                    # tenant's mail on the tenant's schedule, exactly as they
                    # did when this was an allowlist. What they can still do is
                    # opt out of a type entirely, which is what `off` means.
                    "SELECT email FROM users u "
                    "WHERE u.clerk_user_id = ANY(:ids) "
                    "  AND u.email_enabled = true AND u.email IS NOT NULL "
                    "  AND coalesce(u.email_event_cadences->>:etype, 'off') "
                    "      <> 'off'"
                ),
                {"ids": clerk_ids, "etype": event_type},
            )
        ).scalars()
        emails.extend(resolved)
    return await _drop_suppressed(db, sorted({e.strip().lower() for e in emails}))


# How long mail may be withheld per cadence, in hours. `immediate` is 0 — it
# never withholds, it rides the per-event passes. These are elapsed-time
# windows measured from the subscriber's last digest, in UTC; there is no
# wall-clock scheduler and no timezone-local send window.
_CADENCE_WINDOW_HOURS = {"immediate": 0, "daily": 24, "weekly": 168}

# Head-room added to the retirement horizon on top of the longest cadence
# window actually in use. A window comes due on the first poll AFTER it
# elapses, and that poll may fail and retry — without slack, an event created
# moments before a weekly subscriber's window opened could be swept the same
# hour it became sendable.
_CADENCE_RETENTION_GRACE_HOURS = 24

# Absolute ceiling on how long an undispatched row may escape the retirement
# sweep, whatever any subscriber's cadence says. It bounds the sweep (and the
# drain, whose floor this IS) so neither can grow without limit, and it is what
# keeps a withheld backlog safe when the horizon derived from cadences IN USE
# collapses — e.g. the last weekly subscriber downgrades to `immediate` or
# disables email, and `_retention_hours` drops 192h back to 48h in one poll.
_CADENCE_RETENTION_MAX_HOURS = 336  # 14 days

# Which subscriber the CASE branches read, per cadence. Built from the window
# constant above so a new cadence value cannot be added there and silently read
# as 0 hours (= always due) in SQL. Hours are bound as parameters; only the
# cadence names, which are our own constants, are interpolated.
_CADENCE_WINDOW_PARAMS = {
    f"cad_h_{cadence}": hours
    for cadence, hours in _CADENCE_WINDOW_HOURS.items()
    if cadence != "immediate"
}

# Lockstep guards on the three cadence constants above. The enum-parity guard
# lives in the test suite, but these two have to hold at import time because
# breaking either produces a silent wrong answer rather than a failure:
#   - no non-`immediate` window => `_due_interval_sql` emits `CASE col ELSE 0
#     END`, which is a syntax error raised mid-poll, AFTER the immediate passes
#     have already mailed, rolling their stamps back.
#   - a window longer than the ceiling => the sweep retires a subscriber's rows
#     before their window ever comes due. Silent mail loss, the exact failure
#     this story exists to prevent.
assert any(c != "immediate" for c in _CADENCE_WINDOW_HOURS), (
    "_CADENCE_WINDOW_HOURS needs at least one non-immediate cadence"
)
assert (
    max(_CADENCE_WINDOW_HOURS.values()) + _CADENCE_RETENTION_GRACE_HOURS
    <= _CADENCE_RETENTION_MAX_HOURS
), (
    "_CADENCE_RETENTION_MAX_HOURS must cover the longest cadence window "
    "plus the grace, or the sweep retires rows before they come due"
)
# Third lockstep guard, for the per-type cadence maps on `email_subscribers`
# AND `users` — both store the same four values.
# A cadence a recipient may STORE but that has no window here would be read
# by `_due_interval_sql` as 0 hours, i.e. always due, silently downgrading
# that subscriber to per-poll mail. `off` is the one legal extra: it means
# "never", and the queries exclude it before any window is consulted.
assert set(SUBSCRIBER_CADENCES) - {CADENCE_OFF} == set(_CADENCE_WINDOW_HOURS), (
    "SUBSCRIBER_CADENCES and _CADENCE_WINDOW_HOURS must agree, or a stored "
    "cadence reads as 0 hours (always due) in SQL"
)


# ── Email-only subscribers (story 3.5), the third recipient source ────────
# A subscriber's cadence for the row being examined. `->>'` on a missing key
# yields NULL, and the coalesce turns that into `off`: an event type a
# subscriber never chose is never mailed. That is the only safe default for
# someone we are mailing on the strength of a web form.
_SUBSCRIBER_CADENCE = "coalesce(sub.event_cadences->>e.event_type, 'off')"

# An ACCOUNT HOLDER's cadence for the row being examined — the same expression
# against `users`, because per-type-cadence gave `users.email_event_cadences`
# the identical shape. It replaces BOTH of the old predicates at once:
# `u.email_cadence = 'immediate'` (timing) and the `u.email_event_types`
# allowlist (opt-in). One field, one answer, nothing to disagree with.
_USER_CADENCE = "coalesce(u.email_event_cadences->>e.event_type, 'off')"

# Which rows a subscriber may be mailed at all. This is the union of the three
# tenant passes' row shapes, spelled out branch by branch and kept identical to
# `tenant_source` in dispatch_cadence_digests, so the new source cannot admit a
# row shape the existing ones reject. It is also why the subscriber passes
# LEFT JOIN bills: the committee-keyed interim agenda types carry no bill.
_SUBSCRIBER_ROW_SHAPES = """
                  AND (
                        (
                          (
                            e.bill_id IS NOT NULL
                            OR e.event_type = ANY(:committee_keyed_types)
                          )
                          AND e.event_type = ANY(:per_event_types)
                          AND NOT (
                                b.disposition <> 'pending'
                                AND e.event_type = ANY(:live_only_types)
                              )
                        )
                        OR (e.bill_id IS NULL AND e.event_type = ANY(:meeting_types))
                        OR e.event_type = 'topic_match'
                      )
"""

# Everything a subscriber row must satisfy before cadence is even consulted.
# `confirmed_at IS NOT NULL` is the story's own gate: anyone can type anyone
# else's address into a public signup form, so an unconfirmed address receives
# nothing. Enforced at SEND time like every other opt-in here, never at signup
# time, so a confirmation that lands after a row was queued still delivers it.
_SUBSCRIBER_GATES = f"""
                WHERE e.dispatched_at IS NULL
                  AND e.created_at >= (SELECT started_at FROM alert_email_policy WHERE id = 1)
                  AND NOT EXISTS (SELECT 1 FROM alert_email_cancellations c WHERE c.event_id = e.id)
                  AND {LEGACY_OWNED_SQL}
                  AND e.tenant_key IS NOT NULL
                  AND (e.bill_id IS NULL OR NOT bill_is_hidden(e.bill_id))
                  AND sub.confirmed_at IS NOT NULL
                  AND {_NOT_SUPPRESSED_SQL.format(col="sub.email")}
"""


def _due_interval_sql(cadence_col: str) -> str:
    """A subscriber's cadence window as a SQL interval, from `_CADENCE_WINDOW_HOURS`.

    `immediate` never reaches the drain (it is excluded by the queries that use
    this); an unrecognised value reads as 0 and is therefore always due, which
    fails toward delivering rather than toward withholding.
    """
    branches = " ".join(
        f"WHEN '{cadence}' THEN :cad_h_{cadence}"
        for cadence in _CADENCE_WINDOW_HOURS
        if cadence != "immediate"
    )
    return f"make_interval(hours => CASE {cadence_col} {branches} ELSE 0 END)"


async def _retention_hours(db: AsyncSession, floor_hours: int) -> int:
    """How long an undispatched row must survive before the sweep retires it.

    The immediate passes' recency floor is untouched (`floor_hours`); this is
    the RETIREMENT horizon, and it has to cover the longest cadence anyone is
    actually on, or a withheld weekly subscriber's events would be stamped
    `dispatched_at` by the sweep before their window ever came due — silent
    mail loss, which is exactly why story 3.1 left cadence inert.

    Derived from cadences in USE, not from the constant: with no non-immediate
    subscriber configured this returns `floor_hours` unchanged, so the poll's
    outcome is exactly today's.

    Three recipient sources feed it and TWO of them are maps — `users` and
    `email_subscribers` both store a cadence per event type, so every value in
    the map counts, not one column. `tenant_watch_settings` is the one scalar
    left and is deliberately so. Any source left out of this union is a
    population whose withheld backlog the sweep can destroy, so adding a fourth
    means adding a branch here in the same commit.

    This is the SWEEP's horizon alone. The drain floors on
    `_CADENCE_RETENTION_MAX_HOURS` instead, so it always sees everything the
    sweep spared even when this value collapses (the last cadence subscriber
    downgrading to `immediate` drops it back to `floor_hours` in one poll).
    """
    cadences = (
        (
            await db.execute(
                text(
                    """
                    -- Account holders. Cadence is a MAP as of the per-type
                    -- cadence story, so every VALUE in it counts, not one
                    -- column — exactly like the subscriber branch below.
                    -- Reading the old scalar here would collapse the horizon
                    -- to the floor the moment nobody's frozen `email_cadence`
                    -- happened to be non-immediate, and the sweep would stamp
                    -- a live weekly account's withheld backlog dispatched
                    -- before their window ever opened. That is precisely the
                    -- silent mail loss this function exists to prevent.
                    SELECT c.value AS cadence
                    FROM users u
                    CROSS JOIN LATERAL jsonb_each_text(u.email_event_cadences)
                         AS c(key, value)
                    WHERE u.email_enabled = true
                      AND u.email IS NOT NULL
                      AND c.value NOT IN ('immediate', 'off')
                    UNION
                    -- Tenant routing. Still a SCALAR on purpose (see
                    -- models.TenantWatchSettings.notify_cadence) — an org's
                    -- shared notify list has one cadence, not one per type.
                    -- It stays in this union so a weekly tenant's withheld
                    -- backlog is protected exactly as it was.
                    SELECT tws.notify_cadence AS cadence
                    FROM tenant_watch_settings tws
                    WHERE tws.notify_cadence <> 'immediate'
                    UNION
                    -- Email-only subscribers (story 3.5). Cadence is a MAP
                    -- here, so every VALUE in it counts, not one column. The
                    -- horizon has to cover them for the same reason it covers
                    -- the other two: a weekly subscriber's withheld events
                    -- must survive to their window or the sweep stamps them
                    -- dispatched unmailed. `confirmed_at` and the suppression
                    -- check mirror the users branch's `email_enabled` — a
                    -- subscriber with no email path has no backlog worth
                    -- holding open.
                    SELECT c.value AS cadence
                    FROM email_subscribers sub
                    CROSS JOIN LATERAL jsonb_each_text(sub.event_cadences)
                         AS c(key, value)
                    WHERE sub.confirmed_at IS NOT NULL
                      AND c.value NOT IN ('immediate', 'off')
                      AND NOT EXISTS (
                        SELECT 1 FROM email_suppressions es
                        WHERE lower(es.email) = lower(sub.email)
                      )
                    """
                )
            )
        )
        .scalars()
        .all()
    )
    longest = max((_CADENCE_WINDOW_HOURS.get(c, 0) for c in cadences), default=0)
    if longest <= 0:
        return floor_hours
    return max(floor_hours, longest + _CADENCE_RETENTION_GRACE_HOURS)


async def _retire_stale_events(db: AsyncSession, retention_hours: int) -> int:
    """Stamp dispatched_at on undispatched rows older than the retention horizon.

    No pass can still email these rows — but left NULL they grow the table and
    the partial index ix_bill_alert_events_undispatched without bound, and the
    whole backlog would replay if ALERT_DISPATCH_FLOOR_HOURS were ever raised.
    Retiring them marks "aged out of the email outbox"; the in-app feeds don't
    filter on dispatched_at, so swept events still display.

    `retention_hours` comes from `_retention_hours`: the recency floor, widened
    to cover the longest cadence actually in use so a withheld subscriber's
    events survive to their window. With no cadence subscriber it IS the floor.

    That horizon is derived from cadences in use, so it can COLLAPSE — the last
    weekly subscriber downgrades to `immediate` or disables email and it drops
    192h→48h in a single poll, and a subscriber whose sends have been failing
    for longer than the grace is past it too. Either way the backlog would be
    stamped `dispatched_at` unmailed. So a row still owed to a live
    non-`immediate` subscriber is spared until `_CADENCE_RETENTION_MAX_HOURS`,
    the absolute ceiling that keeps the sweep bounded regardless.

    A subscriber who switches back to `immediate` DOES deliberately drop their
    withheld backlog: they asked for immediate delivery, and the immediate
    passes' recency floor will not send rows older than `floor_hours`. That
    drop is bounded by the ceiling and reported by this function's count log —
    intended behaviour, not an accident. Turning `email_enabled` OFF drops it
    the same way and for the same reason: the spare requires a LIVE subscriber,
    and a disabled account has no email path at all, so holding its backlog
    open for two weeks would only bloat the outbox. Re-enabling does not bring
    those events back; they remain visible in the in-app feeds.

    The spare has three branches, one per recipient source. Two of them are
    TYPE-PRECISE — `users` and `email_subscribers` both store cadence as a map,
    so being weekly on agendas must not hold open a document row the same
    person set to `off`. `tenant_watch_settings` stays type-blind because its
    cadence is one scalar for the whole org.

    The ceiling spare is also narrowed to rows the drain could actually SEND.
    Sparing by cadence alone pushed the whole action firehose — every event
    type no pass emails — all the way to the ceiling the moment any one
    subscriber went non-`immediate`, holding rows that were never deliverable.
    Note the DERIVED horizon above is still type-blind: a firehose row is
    retained for the widened window like everything else. Narrowing that too
    means giving the sweep two horizons; deferred, it is index residency
    rather than mail behaviour.
    """
    # What this module's passes could still send. The policy-routed types are
    # not among them (the notification ledger delivers those and never reads
    # `dispatched_at`), so their rows retire at the horizon like the firehose.
    sendable_types = sorted(_LEGACY_PASS_EVENT_TYPES)
    result = await db.execute(
        text(
            """
            UPDATE alert_events e
            SET dispatched_at = now()
            WHERE e.dispatched_at IS NULL
              AND e.created_at < now() - make_interval(hours => :retention_hours)
              AND (
                    e.created_at < now() - make_interval(hours => :max_hours)
                    OR NOT (e.event_type = ANY(:sendable_types))
                    OR (
                         -- First source: an account holder whose map puts
                         -- THIS row's event type on a non-immediate cadence.
                         -- Type-precise since per-type cadence landed, for the
                         -- same reason the subscriber branch below always was:
                         -- being weekly on agendas must not hold open a
                         -- document row that same account set to `off`. It can
                         -- only ever spare FEWER rows than the old scalar
                         -- check, and every row it stops sparing is one no
                         -- drain could have sent anyway ('off' is never mailed,
                         -- 'immediate' rides the per-event passes).
                         NOT EXISTS (
                           SELECT 1 FROM users u
                           WHERE u.id = e.user_id
                             AND u.email_enabled = true
                             AND u.email IS NOT NULL
                             AND coalesce(
                                   u.email_event_cadences->>e.event_type, 'off'
                                 ) NOT IN ('immediate', 'off')
                         )
                         AND NOT EXISTS (
                           SELECT 1 FROM tenant_watch_settings tws
                           WHERE tws.tenant_key = e.tenant_key
                             AND tws.notify_cadence <> 'immediate'
                         )
                         -- Third source: an email-only subscriber whose map
                         -- puts THIS row's event type on a non-immediate
                         -- cadence. Type-precise, unlike the two branches
                         -- above, because a subscriber's cadence is per type:
                         -- being weekly on agendas must not hold a document
                         -- row they set to `off`.
                         AND NOT EXISTS (
                           SELECT 1 FROM email_subscribers sub
                           WHERE sub.tenant_key = e.tenant_key
                             AND sub.confirmed_at IS NOT NULL
                             AND coalesce(
                                   sub.event_cadences->>e.event_type, 'off'
                                 ) NOT IN ('immediate', 'off')
                         )
                       )
                  )
            """
        ),
        {
            "retention_hours": retention_hours,
            "max_hours": _CADENCE_RETENTION_MAX_HOURS,
            "sendable_types": sendable_types,
        },
    )
    await db.commit()
    swept = result.rowcount or 0
    if swept > 0:
        logger.info(
            "notifier: retired %d stale undispatched events past the %dh horizon",
            swept,
            retention_hours,
        )
    return swept


# How many matched watch terms are ever SHOWN, in a headline or a labelled
# line. Collapsing duplicate rows unions their terms, and a popular committee
# can carry seven or more, which reads as noise rather than as evidence. The
# item keeps every term; only the display is capped, and the rest are counted
# so the reader knows the list was longer.
_TERMS_SHOWN = 3


def _terms_and_more(shown: list[str], total: int) -> str:
    extra = total - len(shown)
    return ", ".join(shown) + (f" and {extra} more" if extra > 0 else "")


def _terms_str(terms: list[str]) -> str:
    """Matched terms as quoted headline text, capped. "your watch terms" when
    the row carries none, which is the only honest thing to say then."""
    if not terms:
        return "your watch terms"
    return _terms_and_more([f"“{t}”" for t in terms[:_TERMS_SHOWN]], len(terms))


# ── Digest urgency ────────────────────────────────────────────────────────
# A digest's hierarchy comes from WHEN, not from what kind of event it is. An
# item tied to a meeting inside this window leads the email in its own block;
# everything else is a one-line row. The data is already on the row (every
# meeting-bearing payload carries an ISO `meeting_date`), so this is a ranking,
# not a new lookup.
_URGENT_WINDOW_HOURS = 48

# The label says what the block actually holds. "NEEDS YOU TODAY" sat directly
# above rows reading "Tomorrow, 10:00 AM CT", which is a contradiction in the
# most prominent line of the email. The window is 48 hours, so the heading, the
# subject line and the window constant all say 48 hours, derived from the one
# constant so they cannot drift apart.
DIGEST_SECTION_URGENT = f"Meetings within {_URGENT_WINDOW_HOURS} hours"
DIGEST_SECTION_ROUTINE = "What changed"
DIGEST_SECTION_TOPICS = "Watch term matches"

# ── How many items one digest may RENDER ──────────────────────────────────
# Gmail clips a message at 102KB and hides everything past the cut behind "View
# entire message" — including the unsubscribe footer, which is the one link
# that has to be reachable. The shipped renderer had no ceiling at all: 40
# events rendered 40KB, so a busy week could have pushed the footer below the
# clip.
#
# Collapsing duplicates bought most of the headroom back. These caps are the
# durable half, and they are deliberately well inside the limit: 10 expanded
# urgent cards plus 15 one-line rows is roughly 25KB, a quarter of the budget,
# so no realistic batch can clip the footer. A capped section states what it is
# holding back ("and 7 more"), and the SUBJECT still counts every item, so the
# cap can never make the email understate what changed.
_DIGEST_MAX_URGENT = 10
_DIGEST_MAX_ITEMS = 25


def _now_utc() -> datetime:
    """The clock the digest ranks against. One seam, so a test can freeze it."""
    return datetime.now(tz=ZoneInfo("UTC"))


def _meeting_at(payload: dict) -> datetime | None:
    """A payload's ISO `meeting_date` as an aware datetime, or None.

    Same field `_meeting_when` formats for display, parsed once more here
    because urgency needs the instant rather than the string. Anything that
    won't parse yields None, which reads as "not urgent": a row we cannot
    time is never promoted on a guess.
    """
    raw = payload.get("meeting_date")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    # Naive means UTC here, matching `_format_ct`. The substrate writes offsets.
    return parsed.replace(tzinfo=ZoneInfo("UTC")) if parsed.tzinfo is None else parsed


def _is_urgent(item: dict, now: datetime) -> bool:
    """Does this item hang on a meeting inside the urgency window?

    Future-only on purpose: a hearing that already happened cannot be something
    you need today, and putting it under that heading would spend the one piece
    of hierarchy this email has on a thing nobody can act on.
    """
    meeting_at = item.get("meeting_at")
    if meeting_at is None:
        return False
    return timedelta(0) <= (meeting_at - now) <= timedelta(hours=_URGENT_WINDOW_HOURS)


def _relative_when(meeting_at: datetime, now: datetime, location: str = "") -> str:
    """"Tomorrow, 10:00 AM CT · Room 130", the urgent block's one detail line.

    Relative day beats an absolute date in a block whose whole claim is that
    this one is close. Location is appended only when the payload carries one.
    """
    local = meeting_at.astimezone(CT)
    days = (local.date() - now.astimezone(CT).date()).days
    clock = local.strftime("%-I:%M %p CT")
    if days == 0:
        when = f"Today, {clock}"
    elif days == 1:
        when = f"Tomorrow, {clock}"
    else:
        when = f"{local.strftime('%a %b %-d')} · {clock}"
    return f"{when} · {location}" if location else when


def _short_date(when: datetime | None) -> str:
    """"Aug 4", the right-hand column of a routine row, or "" if undated.

    Naive means UTC, same as `_format_ct`: `last_action_date` comes back from
    the driver without a tzinfo, and letting `astimezone` assume the SERVER's
    local zone would print a date the substrate never said.
    """
    if when is None:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo("UTC"))
    return when.astimezone(CT).strftime("%b %-d")


def _primary_link(item: dict) -> tuple[str, str] | None:
    """Link routine bill headlines to the app; retain explicit source links below."""
    links = item.get("links") or []
    return next((link for link in links if link[0] == "Open in StateGov"), links[0] if links else None)


def _group_rank(item: dict) -> int:
    """Sort key inside the routine block: the documented group order.

    The group HEADINGS are gone from the redesigned digest (hierarchy is by
    urgency now), but the order they encoded is still the right reading order
    and is still deterministic. An unmapped group sorts last rather than
    vanishing.
    """
    try:
        return DIGEST_GROUP_ORDER.index(item.get("group", ""))
    except ValueError:
        return len(DIGEST_GROUP_ORDER)


_TERMS_PREFIX = "Matched terms: "


def _terms_line(terms: list[str]) -> str:
    """The labelled "why you got this" line, capped like `_terms_str`."""
    return _TERMS_PREFIX + _terms_and_more(terms[:_TERMS_SHOWN], len(terms))


def _meeting_identity(payload: dict) -> str:
    """A stable id for the MEETING a payload hangs on, or "" when it names none.

    `meeting_id` when the emitter wrote one, committee plus the meeting instant
    otherwise. Both parts are required for the fallback: two undated meetings of
    the same committee are not the same meeting, and collapsing them would hide
    one behind the other.
    """
    meeting_id = payload.get("meeting_id")
    if isinstance(meeting_id, (str, int)) and str(meeting_id).strip():
        return f"mid:{str(meeting_id).strip()}"
    committee = _pstr(payload.get("committee_name")).lower()
    when = _pstr(payload.get("meeting_date"))
    return f"cm:{committee}@{when}" if committee and when else ""


def _digest_item(
    row: Any, event_type: str | None = None, triage: AmendmentTriage | None = None
) -> dict:
    """Normalize ANY subscribable row into one digest line item.

    Shape — the row contract a digest drain must satisfy:
        {event_type, kind, group, headline, short_headline, detail_lines,
         context_lines, raw_action, action_ts, links, meeting_at, location,
         date_at, terms, payload, bill_number, chamber, dedupe_key}
    `raw_action` is a str (possibly "", rendered as "(none)") for bill-keyed
    rows and None for rows that have no bill action to quote; `links` is a list
    of (label, url) pairs ORDERED SOURCE FIRST, and a link we can't derive is
    simply absent.

    `detail_lines` is the full labelled set (committee, when, location, terms);
    `context_lines` is the same minus everything the item's own headline or the
    urgent block's when-line already says, so a rendered item never states the
    committee or the meeting time twice. Both are built from the same parts
    rather than one being parsed back out of the other.

    `meeting_at` is what the urgency ranking reads and `date_at` is what the
    routine row's date column shows: the meeting when there is one, the last
    ArkLeg action otherwise.

    `dedupe_key` is what `_collapse_duplicates` collapses on: the identity of
    the THING that changed, not of the outbox row. The outbox writes one row per
    (subscription, match), so several rows routinely describe one meeting. A key
    of None means "never collapse this one" and is the safe default for a row
    that carries nothing identifying. `kind`, `terms`, `payload`, `bill_number`
    and `chamber` exist for the merge: they are what a collapsed item needs to
    restate its headline over the UNION of the matched watch terms.

    Headlines come from the same wording helpers the per-event emails use, so
    an item can't read differently here than it does on its own. Every bill
    column is read through getattr: the tenant query LEFT JOINs bills, so a
    document-sourced row arrives without them, and a drain unions row shapes
    across passes. All verbatim substrate data — no synthesis.

    `event_type` may be passed explicitly for a query that filters on a single
    type without selecting the column.

    `triage` is the amendment triage `load_amendment_triage` found for this
    row, or None. A bill item that has one carries the tag in its headline and
    the triage summary as its first context line, directly under the heading;
    `triage_level` records which level was shown. None renders the item
    exactly as before.
    """
    payload = _payload(row)
    etype = event_type or getattr(row, "event_type", None) or ""
    group = DIGEST_GROUPS.get(etype, DIGEST_OTHER_GROUP)
    bill_number = getattr(row, "bill_number", None)

    terms = _matched_terms(payload)
    chamber = getattr(row, "chamber", None)

    if etype in COMMITTEE_KEYED_EVENT_TYPES:
        _, headline, short_headline = _committee_agenda_parts(row, etype)
        committee = _pstr(payload.get("committee_name")) or "A committee"
        location = _pstr(payload.get("location"))
        # The headline already names the committee and the urgent block states
        # the time and room in its own words, so neither is repeated as a
        # labelled context line. `detail_lines` keeps the full labelled set.
        context_lines: list[str] = []
        detail_lines = [f"Committee: {committee}", f"When: {_format_meeting_when(payload)}"]
        if location:
            detail_lines.append(f"Location: {location}")
        if terms:
            detail_lines.append(_terms_line(terms))
            context_lines.append(_terms_line(terms))
        pdf_url = _safe_url(payload.get("agenda_pdf_url"))
        meeting_at = _meeting_at(payload)
        identity = _meeting_identity(payload)
        return {
            "event_type": etype,
            "kind": "agenda",
            "group": group,
            "headline": headline,
            "short_headline": short_headline,
            "detail_lines": detail_lines,
            "context_lines": context_lines,
            "raw_action": None,
            "action_ts": "",
            "links": [("View the agenda PDF", pdf_url)] if pdf_url else [],
            "meeting_at": meeting_at,
            "location": location,
            "date_at": meeting_at,
            "terms": terms,
            "payload": payload,
            "bill_number": None,
            "chamber": chamber,
            # One meeting's agenda is one item however many watch terms or
            # subscriptions matched it. The event type is NOT in the key: a
            # posting and a later revision of the same agenda are the same
            # agenda, and the merge keeps the revision.
            "dedupe_key": ("agenda", identity) if identity else None,
        }

    if bill_number:
        _, headline, short_headline = _bill_event_parts(row, etype, triage)
        if not _triage_tag(triage) or _triage_tag(triage) not in headline:
            triage = None  # not an amendment headline: no tag, so no summary either
        triage_line = _triage_summary(triage)
        title = _pstr(getattr(row, "plain_caption", None)) or _readable_title(getattr(row, "title", None))
        arkleg = _arkleg_url(bill_number, getattr(row, "session_code", None) or "")
        stateleg = _bill_app_url(row)
        links: list[tuple[str, str]] = []
        filing_date = None
        if etype == "fiscal_impact_posted":
            filing_date = _parse_ts(payload.get("posted_at"))
            pdf_url = _pstr(payload.get("pdf_url"))
            if pdf_url.startswith("https://"):
                links.append(("Read the fiscal impact statement", pdf_url))
        amendment_pdf = _amendment_pdf_link(row)
        if amendment_pdf:
            links.append(("Read the amendment", amendment_pdf))
        markup = _watchlist_markup_url(row) if etype == "watchlist_bill_added" else ""
        if markup:
            # The one thing to do with a bill a teammate just listed: open it
            # for markup, from that list. First, so it is the primary link.
            links.append(("Open & mark up", markup))
        if arkleg:
            links.append(("Verify on ArkLeg", arkleg))
        if stateleg and not markup:
            links.append(("Open in StateGov", stateleg))
        if etype == "new_bill_filed":
            filing_date = _parse_ts(payload.get("introduced_date"))
        meeting_at = _meeting_at(payload)
        last_action_at = _parse_ts(payload.get("vote_date") or payload.get("action_date") or payload.get("filed_date") or payload.get("last_action_date")) or getattr(row, "last_action_date", None)
        raw_action = getattr(row, "status", None) or ""
        action_ts = _format_ct(last_action_at)
        trigger = _triggering_action(row)
        if trigger is not None:
            raw_action, action_ts = trigger
        context = [triage_line] if triage_line else []
        context += [title] if title else []
        if trigger is not None:
            context += [f"What happened: {raw_action}", action_ts]
        subject_override = None
        if etype == "watchlist_bill_added":
            added_by = _readable_title(payload.get("added_by_name"), 80)
            if added_by:
                context.append(f"Added by {added_by}")
            subject_override, _, _ = _bill_event_parts(row, etype)
        return {
            "event_type": etype,
            "subject": subject_override,
            "kind": "bill",
            "group": group,
            "headline": headline,
            "short_headline": short_headline,
            "detail_lines": [title] if title else [],
            "context_lines": context,
            "raw_action": raw_action,
            "action_ts": action_ts,
            "links": links,
            "meeting_at": meeting_at,
            "location": _pstr(payload.get("location")),
            "date_at": filing_date or meeting_at or last_action_at,
            "terms": terms,
            "payload": payload,
            "bill_number": bill_number,
            "title": title,
            "chamber": chamber,
            "triage_level": triage.level if triage is not None else None,
            # A watch-term match is one item per BILL, with the terms unioned by
            # the merge; every other bill event keys on its headline, which is
            # where the tally, disposition, amendment number and hearing time
            # already are. Two rows agreeing on all of that are the same news.
            # An important action keys on the action itself: "Rules suspended"
            # twice in one window is two floor actions, not one.
            "dedupe_key": (
                ("bill-topic", getattr(row, "session_code", None), bill_number)
                if etype == "topic_match"
                else ("new-bill", getattr(row, "session_code", None), bill_number)
                if etype == "new_bill_filed"
                else ("watchlist-add", _pstr(payload.get("workspace")),
                      _pstr(payload.get("list_id")), getattr(row, "session_code", None), bill_number)
                if etype == "watchlist_bill_added"
                else ("bill-action", getattr(row, "session_code", None), bill_number, _pstr(payload.get("action_id")))
                if etype == "important_action" and _pstr(payload.get("action_id"))
                else ("fiscal-impact", payload["fiscal_impact_id"], payload.get("content_hash"))
                if etype == "fiscal_impact_posted" and payload.get("fiscal_impact_id")
                else ("bill-vote", getattr(row, "session_code", None), bill_number, payload["vote_id"])
                if etype == "vote_recorded" and payload.get("vote_id")
                else ("bill", getattr(row, "session_code", None), bill_number, etype,
                      payload.get("chamber"), payload.get("meeting_id") or payload.get("committee_id"), headline)
            ),
        }

    # No bill and no committee-keyed agenda: a meeting-document row, or a
    # bill-keyed row whose bill join is missing (a drain unions row shapes).
    # No StateLeg deep link exists for either. Only what the payload actually
    # carries becomes a labelled line — printing "Committee: Committee" or
    # "Document: a document" for a row holding neither states a fact the
    # substrate never did.
    committee = _pstr(payload.get("committee_name"))
    label = _pstr(payload.get("document_label"))
    doc_url = _safe_url(payload.get("document_url"))
    batch_docs: list[tuple[str, str]] = []
    if isinstance(payload.get("documents"), list):
        for entry in payload["documents"]:
            if not isinstance(entry, dict):
                continue
            d_label = _pstr(entry.get("label"))
            d_url = _safe_url(entry.get("url"))
            if d_label or d_url:
                batch_docs.append((d_label, d_url))
    if not batch_docs and (label or doc_url):
        batch_docs = [(label, doc_url)]
    detail_lines = []
    if committee:
        detail_lines.append(f"Committee: {committee}")
    if len(batch_docs) > 1:
        detail_lines.extend(f"Document: {dl}" for dl, _ in batch_docs if dl)
    elif label:
        detail_lines.append(f"Document: {label}")
    if etype in MEETING_EMAILABLE_EVENT_TYPES or committee or label:
        _, headline, short_headline = _meeting_document_parts(row, etype)
    else:
        # Nothing identifies this row but its type. Say that and no more.
        headline = etype.replace("_", " ").capitalize() or "Update"
        short_headline = headline
    meeting_at = _meeting_at(payload)
    identity = _meeting_identity(payload)
    # The headline names the committee, so the labelled committee line is not
    # repeated in an expanded item. The document label is not in the headline
    # and stays.
    context_lines = [line for line in detail_lines if not line.startswith("Committee: ")]
    item = {
        "event_type": etype,
        "kind": "doc",
        "group": group,
        "headline": headline,
        "short_headline": short_headline,
        "detail_lines": detail_lines,
        "context_lines": context_lines,
        "raw_action": None,
        "action_ts": "",
        "links": [("Verify on ArkLeg", doc_url)] if doc_url else [],
        "meeting_at": meeting_at,
        "location": _pstr(payload.get("location")),
        "date_at": meeting_at,
        "terms": terms,
        "payload": payload,
        "bill_number": None,
        "chamber": chamber,
        "documents": batch_docs,
        # One MEETING's documents are one item: a hearing that posts five
        # exhibits produced five rows that each said "a document was posted",
        # which fragments one event into five. The merge names the meeting once
        # and lists the documents under it. The event type stays in the key
        # because adding a document and removing it are opposite news, and the
        # label/url only key a row we could not tie to a meeting at all.
        "dedupe_key": (
            ("doc", etype, identity)
            if identity
            else ("doc", etype, "", label, doc_url)
            if (label or doc_url)
            else None
        ),
    }
    if len(batch_docs) > 1:
        item = _restate_documents(item, batch_docs)
    return item


# ── Collapsing duplicate items ────────────────────────────────────────────
# The outbox writes one `alert_events` row per (subscription, match). A meeting
# that satisfies several watch terms, or several of a tenant's subscriptions,
# therefore arrives at the renderer as several rows saying the same thing. On
# 2026-08-05 that put ONE meeting (ENERGY - JOINT, Thu Aug 6) into a digest six
# times and made the subject line claim 40 changes where there were about 8.
#
# The fix is here rather than in the emitters or the queries because the rows
# are not wrong: each really is a distinct match, each is still stamped
# dispatched, and each still shows in the in-app feeds. It is the EMAIL that
# should say a thing once.

# Which event type survives when two rows collapse onto one key. A revision
# outranks the original posting: "they changed the agenda" is the newer and the
# more actionable of the two statements. Everything else is 0 and ties go to
# the first row seen, which keeps the order deterministic.
_EVENT_SIGNIFICANCE = {"agenda_published": 1, "agenda_revised": 2}


class _MergedRow:
    """A row stand-in carrying only what the wording helpers read.

    A collapsed watch-term item has to restate its headline over the UNION of
    the terms, and the only correct way to phrase that is the helper the
    original headline came from. Handing it a stand-in keeps the wording
    single-homed instead of re-implementing the branch here.
    """

    def __init__(self, bill_number: Any, chamber: Any, payload: dict) -> None:
        self.bill_number = bill_number
        self.chamber = chamber
        self.payload = payload


def _union_terms(*term_lists: Any) -> list[str]:
    """Every matched term across duplicates, first-seen order, no repeats."""
    seen: list[str] = []
    for terms in term_lists:
        for term in terms or []:
            if term not in seen:
                seen.append(term)
    return seen


def _restate_terms(item: dict, terms: list[str]) -> dict:
    """`item` restated over a merged set of watch terms.

    The terms are the "why this matched" line, which is a trust requirement, so
    collapsing must union them rather than keep whichever row happened to land
    first. Where they are SHOWN differs by branch: an agenda item carries them
    as a labelled line, a watch-term match carries them inside its headline.
    """
    merged = dict(item)
    merged["terms"] = terms
    payload = dict(item.get("payload") or {})
    payload["matched_terms"] = terms
    merged["payload"] = payload

    if item.get("kind") == "agenda":
        for field in ("detail_lines", "context_lines"):
            lines = [
                line
                for line in (item.get(field) or [])
                if not line.startswith(_TERMS_PREFIX)
            ]
            if terms:
                lines.append(_terms_line(terms))
            merged[field] = lines
    elif item.get("event_type") == "topic_match":
        parts = _bill_event_parts if item.get("kind") == "bill" else _meeting_document_parts
        _, merged["headline"], merged["short_headline"] = parts(
            _MergedRow(item.get("bill_number"), item.get("chamber"), payload),
            "topic_match",
        )
    return merged


# How many of a merged item's documents are listed with their own link. Beyond
# this the item says how many more there are: an expanded card is a summary,
# and the meeting's own agenda page holds the full set.
_DIGEST_MAX_DOCUMENTS = 5


def _union_documents(*doc_lists: Any) -> list[tuple[str, str]]:
    """Every (label, url) across duplicates, first-seen order, no repeats."""
    seen: list[tuple[str, str]] = []
    for docs in doc_lists:
        for doc in docs or []:
            if doc not in seen:
                seen.append(doc)
    return seen


def _restate_documents(item: dict, documents: list[tuple[str, str]]) -> dict:
    """`item` restated as ONE item covering several documents of one meeting.

    Each document keeps its own label and its own link, so nothing a reader
    could click is lost to the merge; only the repetition is.
    """
    payload = item.get("payload") or {}
    committee = _pstr(payload.get("committee_name")) or "Committee"
    headline, short_headline = _multi_document_parts(
        item.get("event_type", ""),
        committee,
        len(documents),
        _meeting_when(payload, ""),
        item.get("terms") or [],
    )
    listed = documents[:_DIGEST_MAX_DOCUMENTS]
    hidden = len(documents) - len(listed)
    context_lines = [label for label, url in listed if label and not url]
    if hidden:
        context_lines.append(f"and {hidden} more")
    merged = dict(item)
    merged.update(
        {
            "headline": headline,
            "short_headline": short_headline,
            "documents": documents,
            "detail_lines": [f"Committee: {committee}"]
            + [f"Document: {label}" for label, _ in documents if label],
            "context_lines": context_lines,
            "links": [(label or "Verify on ArkLeg", url) for label, url in listed if url],
        }
    )
    return merged


def _merge_items(kept: dict, dupe: dict) -> dict:
    """Two items describing the same thing, as one item.

    Keeps the most significant event type, the union of the matched terms, the
    union of the documents (a hearing's exhibits are one event, not five), the
    earliest meeting time, and a link if either had one. Nothing a reader could
    act on is dropped by a collapse.
    """
    winner, loser = (kept, dupe)
    if _EVENT_SIGNIFICANCE.get(dupe.get("event_type", ""), 0) > _EVENT_SIGNIFICANCE.get(
        kept.get("event_type", ""), 0
    ):
        winner, loser = dupe, kept

    terms = _union_terms(kept.get("terms"), dupe.get("terms"))
    merged = (
        _restate_terms(winner, terms)
        if terms != (winner.get("terms") or [])
        else dict(winner)
    )

    if winner.get("kind") == "doc":
        documents = _union_documents(kept.get("documents"), dupe.get("documents"))
        if len(documents) > 1:
            merged = _restate_documents(merged, documents)

    times = [
        t
        for t in (kept.get("meeting_at"), dupe.get("meeting_at"))
        if t is not None
    ]
    earliest = min(times) if times else None
    if earliest is not None and earliest != winner.get("meeting_at"):
        if winner.get("date_at") == winner.get("meeting_at"):
            merged["date_at"] = earliest
        merged["meeting_at"] = earliest

    if not merged.get("links"):
        merged["links"] = loser.get("links") or []
    return merged


def _collapse_duplicates(items: list[dict]) -> list[dict]:
    """One item per distinct thing that changed, in first-seen order.

    Items with no `dedupe_key` are never collapsed: a row that carries nothing
    identifying is safer shown twice than silently merged into something it may
    not be. Genuinely different meetings of the same committee keep their own
    items, because the key carries the meeting instant (or a `meeting_id`), not
    just the committee.
    """
    merged: dict[Any, dict] = {}
    order: list[Any] = []
    for index, item in enumerate(items):
        key = item.get("dedupe_key") or ("unique", index)
        if key in merged:
            merged[key] = _merge_items(merged[key], item)
        else:
            merged[key] = dict(item)
            order.append(key)
    return [merged[key] for key in order]


# Live StateGov identity: stategov.io/assets/site/site.css (2026-11-05).
# Rust owns actions and meeting context. All essential content remains text.
_MAIL_BG = "#F1F1F4"
_MAIL_SURFACE = "#FFFFFF"
_MAIL_INK = "#14161A"
_MAIL_MUTED = "#3B4048"
_MAIL_FAINT = "#4B525C"
_MAIL_RULE = "#E6E9ED"
_MAIL_CARD = "#F6EEEA"
_MAIL_ACCENT = "#8B3A1E"
_MAIL_FONT = "'Helvetica Neue',Arial,Helvetica,sans-serif"
_MAIL_MARK_URL = "https://stategov.io/apple-touch-icon.png"

_DIGEST_CSS = """
    :root { color-scheme: only light; }
    @media only screen and (max-width: 600px) {
      .sg-shell { width: 100% !important; border-radius: 0 !important; }
      .sg-outer { padding: 0 !important; }
      .sg-inset { padding-left: 20px !important; padding-right: 20px !important; }
      .sg-lead { font-size: 32px !important; }
    }
"""


def _plural(n: int, singular: str, plural: str) -> str:
    return f"{n} {singular}" if n == 1 else f"{n} {plural}"


def _digest_subject(n: int, urgent_n: int, legacy_topic_wording: bool) -> str:
    """The subject line: counts first, specifics in the preheader.

    Three rules, learned the hard way:

    1. The counts are of DISTINCT changes, taken after `_collapse_duplicates`.
       "40 things moved. 6 need you today." was 40 outbox rows describing about
       eight meetings, one of them counted six times, and the reader disproved
       it by scrolling.
    2. The count that matters leads. What is inside the 48-hour window is the
       reason to open the email now; everything else is a remainder.
    3. It stays short. A phone shows roughly 35 to 45 characters, so specifics
       (which committee, which hearing, when) belong in the preheader, which has
       room for them. A subject built from substrate text has no length bound at
       all: a truncated one read `matches “infrastructure”, “workforce”....`,
       four dots and no information.

    Longest form here is about 40 characters. The all-topic_match batch keeps
    its shipped wording, EXCEPT when one of those matches is inside the window:
    then the window count is the news.
    """
    if legacy_topic_wording:
        return (
            "1 new filing matches your watch terms"
            if n == 1
            else f"{n} new filings match your watch terms"
        )
    if not urgent_n:
        return _plural(n, "change", "changes")
    lead = f"{urgent_n} in the next {_URGENT_WINDOW_HOURS} hours"
    rest = n - urgent_n
    if not rest:
        return lead
    return f"{lead}, {_plural(rest, 'other change', 'other changes')}"


def _link_html(label: str, url: str, *, primary: bool = False) -> str:
    return (
        f'<a class="{"sg-link" if primary else "sg-muted"}" href="{_esc_attr(url)}" style="color:{_MAIL_ACCENT if primary else _MAIL_MUTED};'
        f'text-decoration:underline;font-weight:{700 if primary else 400};display:inline-block;'
        f'padding:8px 14px 8px 0;">{_esc(label)}</a>'
    )


def _item_links_html(item: dict, *, lead: bool = False) -> str:
    """One prominent destination for the lead, quiet provenance underneath."""
    primary = _primary_link(item)
    parts = []
    if primary:
        label = f"Open {item['bill_number']}" if item.get("bill_number") and primary[0] == "Open in StateGov" else primary[0]
        if lead:
            parts.append(
                '<div style="padding:18px 0 10px;">'
                f'<a href="{_esc_attr(primary[1])}" style="display:inline-block;'
                f'background-color:{_MAIL_ACCENT};color:#FFFFFF;border:1px solid {_MAIL_ACCENT};'
                'border-radius:7px;padding:14px 20px;font-size:16px;line-height:22px;'
                f'font-weight:700;text-decoration:none;mso-padding-alt:14px 20px;">{_esc(label)}</a></div>'
            )
        else:
            parts.append(_link_html(label, primary[1], primary=True))
    sources = [link for link in item.get("links", []) if primary is None or link[1] != primary[1]]
    if sources:
        source_links = ''.join(
            '<span style="display:inline-block;white-space:nowrap;">'
            + _link_html(*link) + '</span> '
            for link in sources
        )
        parts.append(('<div style="font-size:14px;line-height:1.5;">' + source_links + '</div>') if lead else source_links)
    return '<div style="font-size:15px;line-height:1.5;">' + ''.join(parts) + '</div>'


def _section_heading_html(label: str, *, urgent: bool = False) -> str:
    """A section heading row. Upcoming meetings use rust; the rest are quiet.

    A real `<h2>`, not a styled cell. The sections ARE the document's outline,
    and a screen reader that can't jump between them has to hear the whole
    email in order to find out whether anything needs attention today. The
    element sits inside the table cell with its margins zeroed inline, so the
    Outlook-safe scaffold is unchanged.
    """
    colour = _MAIL_ACCENT if urgent else _MAIL_MUTED
    cls = ' class="sg-link"' if urgent else ' class="sg-muted"'
    return (
        '<tr><td style="padding:18px 0 10px;">'
        f'<h2{cls} style="margin:0;font-family:{_MAIL_FONT};'
        f"font-size:12px;font-weight:700;text-transform:uppercase;"
        f'letter-spacing:1px;color:{colour};">{_esc(label)}</h2>'
        "</td></tr>"
    )


def _overflow_html(hidden: int) -> str:
    """The honest tail of a capped section."""
    return (
        f'<tr><td class="sg-muted" style="padding:5px 0;font-family:{_MAIL_FONT};'
        f'font-size:14px;font-style:italic;color:{_MAIL_MUTED};">'
        f"{_esc(_overflow_label(hidden))}</td></tr>"
    )


def _overflow_label(hidden: int) -> str:
    """"and 7 more" — the count the cap owes the reader, in both bodies."""
    return f"and {hidden} more"


def _urgent_headline(item: dict) -> str:
    """The headline an expanded item shows.

    The short form when the block is about to state the meeting time in its own
    words, the full one otherwise. Both come from the same wording helper, so
    the trimmed version can't say something the per-event email doesn't.
    """
    if item.get("meeting_at") is None:
        return item["headline"]
    return item.get("short_headline") or item["headline"]


def _item_when(item: dict, now: datetime) -> str:
    """An agenda removal must not imply that the bill remains scheduled."""
    when = _relative_when(item["meeting_at"], now, item.get("location") or "")
    if item.get("event_type") == "agenda_changed" and item.get("payload", {}).get("change") == "removed":
        return f"Agenda time: {when}"
    return when


def _display_headline(item: dict, *, urgent: bool = False) -> str:
    if item.get("kind") == "bill" and item.get("event_type") == "topic_match":
        return f"{item['bill_number']}: New filing matches your watch"
    return _urgent_headline(item) if urgent else item["headline"]


def _display_context(item: dict) -> list[str]:
    lines = list(item.get("context_lines") or [])
    if item.get("kind") == "bill" and item.get("event_type") == "topic_match" and item.get("terms"):
        lines.append(_terms_line(item["terms"]))
    return lines


def _headline_html(item: dict, headline: str, *, lead: bool) -> str:
    """A complete accessible heading, with a distinct visual lead identity."""
    bill = item.get("bill_number")
    full_headline = headline
    identity = ""
    prefix = f"{bill}: " if bill else ""
    if lead and prefix and headline.startswith(prefix):
        headline = headline[len(prefix):]
        chamber = _chamber_long(item.get("chamber"))
        identity = (
            f'<div class="sg-link" style="font-size:14px;line-height:1.5;'
            f'font-weight:700;color:{_MAIL_ACCENT};padding-bottom:8px;">'
            f'{_esc(bill)}{(" · " + _esc(chamber)) if chamber else ""}</div>'
        )
    return (
        identity
        + f'<h3 aria-label="{_esc_attr(full_headline)}" class="sg-ink {"sg-lead" if lead else ""}" style="margin:0;'
        f'font-size:{36 if lead else 20}px;line-height:1.2;font-weight:700;'
        f'letter-spacing:{"-1.2" if lead else "-0.4"}px;color:{_MAIL_INK};overflow-wrap:break-word;">'
        f'{_esc(headline)}</h3>'
    )


def _context_html(item: dict, *, lead: bool) -> str:
    parts = []
    for line in _display_context(item):
        is_title = line == item.get("title")
        parts.append(
            f'<div class="{"sg-ink" if is_title else "sg-muted"}" '
            f'style="font-size:{18 if lead and is_title else 16}px;line-height:1.6;'
            f'color:{_MAIL_INK if is_title else _MAIL_MUTED};padding-top:{12 if is_title else 8}px;">'
            f'{_esc(line)}</div>'
        )
    return "".join(parts)


def _urgent_html(item: dict, now: datetime, *, lead: bool = False) -> str:
    """Lead with the change; group known committee, time and room together."""
    parts = [_headline_html(item, _display_headline(item, urgent=True), lead=lead), _context_html(item, lead=lead)]
    if item.get("meeting_at") is not None:
        when = _item_when(item, now)
        local = item["meeting_at"].astimezone(CT)
        absolute = local.strftime("%a, %b %-d, %Y")
        committee = _pstr(item.get("payload", {}).get("committee_name")) if item.get("bill_number") else ""
        if lead:
            # The date tile carries real information and survives forwarded mail.
            parts.append(
                f'<table class="sg-time sg-when" role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                f'style="margin-top:18px;background-color:{_MAIL_CARD};color:{_MAIL_ACCENT};border-radius:8px;">'
                '<tr><td width="64" valign="top" style="padding:16px 0 16px 14px;width:64px;">'
                f'<div style="font-size:12px;font-weight:700;letter-spacing:1px;">{_esc(local.strftime("%b").upper())}</div>'
                f'<div style="font-size:32px;font-weight:700;line-height:1.1;letter-spacing:-1px;">{local.day}</div>'
                f'<div style="font-size:12px;line-height:1.5;">{local.year}</div></td>'
                '<td style="padding:16px 14px;">'
                + (f'<div style="font-size:14px;line-height:1.5;padding-bottom:4px;">{_esc(committee)}</div>' if committee else '')
                + f'<div style="font-size:16px;font-weight:700;line-height:1.5;">{_esc(when).replace(" · ", "<br>")}</div>'
                '</td></tr></table>'
            )
        else:
            parts.append(
                f'<div class="sg-muted" style="padding-top:8px;font-size:14px;line-height:1.5;color:{_MAIL_MUTED};">'
                + (f'{_esc(committee)}<br>' if committee else '')
                + f'{_esc(when)}<br>{_esc(absolute)}</div>'
            )
    raw_action = item.get("raw_action")
    # Triggering action already appears in context for votes and important actions.
    if raw_action and not any(raw_action in line for line in item.get("context_lines") or []):
        parts.append(
            f'<div class="sg-muted" style="font-size:14px;line-height:1.5;color:{_MAIL_MUTED};padding-top:12px;">'
            f'Latest action: {_esc(raw_action)}</div>'
        )
        if item.get("action_ts"):
            parts.append(
                f'<div class="sg-muted" style="font-size:14px;color:{_MAIL_MUTED};padding-top:4px;">'
                f'{_esc(item["action_ts"])}</div>'
            )
    parts.append(_item_links_html(item, lead=lead))
    return (
        '<tr><td style="padding:0;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'class="{"sg-card" if lead else "sg-support"}"><tr>'
        f'<td class="sg-rule" style="padding:{"16px 0 24px" if lead else "22px 0"};'
        f'border-bottom:1px solid {_MAIL_RULE};font-family:{_MAIL_FONT};">'
        + "".join(parts) + "</td></tr></table></td></tr>"
    )


def _routine_date(item: dict) -> str:
    """The row's right-hand date, or "" when the headline already said it.

    An agenda headline states the meeting date AND time in full, so the column
    would be a third copy of the same fact on one line. A bill action's date is
    nowhere in its headline, so that one keeps its column.
    """
    meeting_at = item.get("meeting_at")
    if meeting_at is not None and item.get("date_at") == meeting_at:
        return ""
    if item.get("action_ts") and item["action_ts"] in (item.get("context_lines") or []):
        return ""
    return _short_date(item.get("date_at"))


def _routine_html(item: dict, *, lead: bool = False) -> str:
    """A distinct bill identity, change, title and one clear destination."""
    date = _routine_date(item)
    date_html = f'<div class="sg-muted" style="font-size:14px;color:{_MAIL_MUTED};padding-top:8px;">{_esc(date)}</div>' if date else ''
    return (
        f'<tr><td class="sg-rule" style="padding:{"16px 0 24px" if lead else "22px 0"};'
        f'border-bottom:1px solid {_MAIL_RULE};font-family:{_MAIL_FONT};">'
        + _headline_html(item, _display_headline(item), lead=lead)
        + _context_html(item, lead=lead)
        + date_html + _item_links_html(item, lead=lead) + '</td></tr>'
    )


def _urgent_text(item: dict, now: datetime) -> list[str]:
    """The plain-text twin of `_urgent_html`: same facts, same order."""
    lines = [f"• {_display_headline(item, urgent=True)}"]
    meeting_at = item.get("meeting_at")
    if meeting_at is not None:
        committee = _pstr(item.get("payload", {}).get("committee_name")) if item.get("bill_number") else ""
        if committee:
            lines.append(f"    {committee}")
        lines.append(f"    {_item_when(item, now)}")
        lines.append(f"    {meeting_at.astimezone(CT).strftime('%a, %b %-d, %Y')}")
    lines += [f"    {line}" for line in _display_context(item)]
    raw_action = item.get("raw_action")
    if raw_action and not any(raw_action in line for line in _display_context(item)):
        lines.append(f"    Latest action: {raw_action}")
        if item.get("action_ts"):
            lines.append(f"    {item['action_ts']}")
    lines += [f"    {label}: {url}" for label, url in item.get("links") or []]
    lines.append("")
    return lines


def _routine_text(item: dict) -> list[str]:
    """Plain-text counterpart with the same facts and all links spelled out."""
    date = _routine_date(item)
    lines = [f"• {_display_headline(item)}" + (f" ({date})" if date else "")]
    lines += [f"    {line}" for line in _display_context(item)]
    lines += [f"    {label}: {url}" for label, url in item.get("links") or []]
    lines.append("")
    return lines


def _render_digest(items: list[dict], recipient: str) -> tuple[str, str, str] | None:
    """One digest email covering N events of ANY type for a single recipient.

    Returns (subject, html, text), or None for an empty batch — a quiet period
    is a first-class outcome, and returning None rather than an empty-bodied
    digest means there is no string for a caller to hand Resend.

    Hierarchy is by URGENCY, not by category (2026-08-05 alerts plan, part 2).
    Three sections, each omitted when empty:

      NEEDS YOU TODAY  anything hanging on a meeting inside 48 hours, expanded,
                       soonest first.
      ALSO CHANGED     everything else, one line each, ordered by the same
                       DIGEST_GROUP_ORDER the old headings encoded.
      YOUR TOPICS      watch-term matches, one line each.

    Provenance is not removed, it is demoted: the raw ArkLeg action stays
    inline in the urgent block and moves behind the routine row's source link
    everywhere else. A link we can't build is still omitted, never faked, and
    both bodies carry the same links.

    Duplicate rows are collapsed BEFORE any of that (see
    `_collapse_duplicates`), so a meeting matched by six subscriptions is one
    item here and the subject's counts are counts of distinct changes. The
    number of items RENDERED is capped; the counts are not, and a capped section
    says how many it is holding back.
    """
    if not items:
        return None

    settings = get_settings()
    manage_url = f"{settings.web_base_url.rstrip('/')}/lists"
    now = _now_utc()
    items = _collapse_duplicates(items)
    n = len(items)

    urgent = sorted(
        (it for it in items if _is_urgent(it, now)),
        key=lambda it: it["meeting_at"],
    )
    rest = [it for it in items if not _is_urgent(it, now)]
    topics = [it for it in rest if it["event_type"] == "topic_match"]
    routine = sorted(
        (it for it in rest if it["event_type"] != "topic_match"), key=_group_rank
    )

    all_topic_match = all(it["event_type"] == "topic_match" for it in items)
    # The lead is the top item of the top non-empty section, which is the same
    # judgement the section order itself makes.
    ordered = urgent + routine + topics
    lead = ordered[0]
    subject = _digest_subject(n, len(urgent), all_topic_match and not urgent)
    kinds = {it["event_type"] for it in items}
    if n == 1 and lead.get("subject"):
        subject = _readable_title(lead["subject"], 160)
    elif n == 1 and lead.get("bill_number"):
        subject = lead["short_headline"]
        if lead.get("title"):
            subject += " · " + _readable_title(lead["title"], 65)
        subject = _readable_title(subject, 160)
    elif kinds == {"new_bill_filed"}:
        # A heavy filing day is one email that says how many, not one per bill.
        subject = f"{n} new bills filed · StateGov"
    elif kinds == {"watchlist_bill_added"}:
        lists = {_readable_title(it.get("payload", {}).get("list_name"), 80) for it in items}
        where = lists.pop() if len(lists) == 1 else ""
        subject = f"{n} bills added to {where or 'your watch lists'} · StateGov"
    if kinds == {"new_bill_filed"}:
        footer = "You're getting this because you chose to hear about every new bill filed."
    elif kinds == {"watchlist_bill_added"}:
        footer = "You're getting this because a teammate added a bill to a watch list you can open."
    elif all_topic_match:
        footer = "You're getting this because new filings matched your watch terms."
    else:
        footer = (
            "You're getting this because you follow these bills, committees "
            "and watch terms."
        )

    # The inbox preview line, set rather than left to whatever text falls first.
    # The subject is counts only, so this is where the specifics go: the top
    # item in its own words, plus when and where its meeting is. There is real
    # room here (clients show ~100 characters), which is exactly why the
    # substrate text belongs in this line and not in the subject.
    preheader = lead.get("short_headline") or lead["headline"]
    if lead.get("meeting_at") is not None:
        preheader += f" · {_relative_when(lead['meeting_at'], now, lead.get('location') or '')}"

    text_lines: list[str] = ["StateGov alerts", ""]
    html_rows: list[str] = []
    budget = _DIGEST_MAX_ITEMS
    for label, section, is_urgent_section in (
        (DIGEST_SECTION_URGENT, urgent, True),
        (DIGEST_SECTION_ROUTINE, routine, False),
        (DIGEST_SECTION_TOPICS, topics, False),
    ):
        if not section:
            continue
        cap = min(budget, _DIGEST_MAX_URGENT) if is_urgent_section else budget
        shown = section[:cap]
        hidden = len(section) - len(shown)
        budget -= len(shown)
        if n > 1:
            html_rows.append(_section_heading_html(label, urgent=is_urgent_section))
            text_lines += [label, ""]
        for it in shown:
            if is_urgent_section:
                text_lines += _urgent_text(it, now)
                html_rows.append(_urgent_html(it, now, lead=it is lead))
            else:
                text_lines += _routine_text(it)
                html_rows.append(_routine_html(it, lead=it is lead))
        if hidden:
            text_lines += [_overflow_label(hidden), ""]
            html_rows.append(_overflow_html(hidden))

    text_lines += [
        "--",
        footer,
        f"Manage tracking: {manage_url}",
        *_footer_text_lines(recipient),
    ]
    text_body = "\n".join(text_lines).strip()

    overview = _plural(n, "change", "changes")
    masthead = (
        f'<tr><td class="sg-inset" style="padding:24px 32px 0;font-family:{_MAIL_FONT};">'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%"><tr>'
        '<td><table role="presentation" cellpadding="0" cellspacing="0" border="0" '
        f'bgcolor="{_MAIL_INK}" style="background-color:{_MAIL_INK};border-radius:8px;"><tr>'
        f'<td style="padding:8px 8px 8px 10px;"><img src="{_MAIL_MARK_URL}" '
        'alt="" width="36" height="36" style="display:block;border:0;border-radius:5px;background-color:#FFFFFF;"></td>'
        '<td style="padding:8px 12px 8px 0;"><h1 style="margin:0;font-size:22px;line-height:1.2;'
        'font-weight:700;letter-spacing:-0.8px;color:#FFFFFF;">StateGov</h1></td>'
        '</tr></table></td>'
        f'<td class="sg-muted" align="right" style="font-size:12px;line-height:1.5;color:{_MAIL_MUTED};">Arkansas<br>Legislative alerts</td>'
        '</tr></table></td></tr>'
    )
    overview_row = (
        f'<tr><td class="sg-muted" style="padding:20px 0 4px;font-family:{_MAIL_FONT};font-size:14px;line-height:1.5;color:{_MAIL_MUTED};">'
        f'{_esc(now.astimezone(CT).strftime("%b %-d, %Y"))}'
        + (f' &nbsp;·&nbsp; {_esc(overview)}' if n > 1 else "") + '</td></tr>'
    )
    footer_row = (
        f'<tr><td class="sg-muted" style="padding:24px 0 28px;font-family:{_MAIL_FONT};'
        f'font-size:14px;line-height:1.6;color:{_MAIL_FAINT};">{_esc(footer)} '
        f'<a href="{_esc_attr(manage_url)}" style="color:{_MAIL_FAINT};">'
        f"Manage tracking</a>.{_footer_html(recipient)}</td></tr>"
    )

    html_body = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>{_esc(subject)}</title>
<style>{_DIGEST_CSS}</style>
</head>
<body class="sg-bg" style="margin:0;padding:0;background-color:{_MAIL_BG};">
<div style="display:none;font-size:1px;line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden;mso-hide:all;">{_esc(preheader)}{"&#847;&zwnj;&nbsp;" * 40}</div>
<table role="presentation" class="sg-bg" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:{_MAIL_BG};">
<tr><td class="sg-outer" align="center" style="padding:28px 12px;">
<!--[if mso]><table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->
<table role="presentation" class="sg-shell sg-surface" width="600" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;background-color:{_MAIL_SURFACE};border-radius:12px;box-shadow:0 2px 4px #14161A08,0 16px 40px -20px #14161A30;">
{masthead}
<tr><td class="sg-inset" style="padding:0 32px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
{overview_row}
{"".join(html_rows)}
{footer_row}
</table>
</td></tr>
</table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr>
</table>
</body></html>"""
    return subject, html_body, text_body


def _fact_is_current(row: Any) -> bool:
    """Reject known old facts even when their outbox row was just created."""
    payload = _payload(row)
    if payload.get("baseline"):
        return False
    if re.search(r"\btest bill\b", getattr(row, "title", None) or "", re.I):
        return False
    field = {"status_changed": "last_action_date", "amendment_filed": "filed_date",
             "agenda_amendment": "filed_date", "vote_recorded": "vote_date",
             "important_action": "action_date", "topic_match": "introduced_date"}.get(getattr(row, "event_type", None))
    if field is None or payload.get("source") == "meeting_document":
        return True
    value = payload.get(field)
    if not value:
        return field not in payload  # Explicitly unknown source dates cannot claim news.
    fact_at = _parse_ts(value)
    created_at = getattr(row, "created_at", None)
    if fact_at is None or created_at is None:
        return False
    if fact_at.tzinfo is None:
        fact_at = fact_at.replace(tzinfo=CT)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=ZoneInfo("UTC"))
    return fact_at >= created_at - timedelta(hours=get_settings().alert_dispatch_floor_hours)


def _normalize_or_skip(row: Any, triage: AmendmentTriage | None = None) -> dict | None:
    """`_digest_item` for a dispatch loop, or None if the row won't normalize.

    Same reasoning as the render guard below: by the time the digest pass runs,
    the per-event passes have already sent real email on this poll's single
    transaction. An exception escaping here would abort the poll, roll their
    `dispatched_at` stamps back, and re-send those emails next poll. So one bad
    row costs its own delivery, not everyone else's: it stays undispatched,
    retries next poll, and ages out through the retirement sweep.

    The row's OWN `event_type` decides the wording and the group — both digest
    queries select it. Hard-coding `"topic_match"` here would be invisible
    today (both WHERE clauses filter to that type) and wrong the moment story
    3.3's drain feeds this same seam a mixed batch: every vote and status
    change in it would render, and be grouped, as a watch-term match. The
    literal stays only as the fallback for a row that carries no type at all.

    `triage` is this row's amendment triage from `load_amendment_triage`.
    """
    try:
        if not _fact_is_current(row):
            return None
        return _digest_item(row, getattr(row, "event_type", None) or "topic_match", triage)
    except Exception:
        logger.exception(
            "notifier: digest item skipped, alert_events id=%s",
            getattr(row, "id", None),
        )
        return None


async def dispatch_cadence_digests(
    db: AsyncSession, *, start_attempts: int = 0
) -> tuple[int, int, int, int]:
    """Collect due daily/weekly events across all three recipient sources.

    Preserve existing cadence clocks and eligibility gates. The shared durable
    delivery helper records per-recipient receipts before sending, so partial
    failures and provider retries cannot replay a successful recipient.
    Advance clocks only after all eligible work in a bucket has completed.
    """
    settings = get_settings()
    # The second condition is the unsubscribe-link compliance gate. Its parent
    # already logged and returned, so this one is silent; it exists because
    # both digest functions are public and the tests call them directly, and
    # neither may become a path that sends mail with no way out of it.
    if not settings.resend_api_key or not settings.email_link_secret:
        return 0, 0, 0, start_attempts

    # The drain floors on the retention CEILING, not on `_retention_hours`.
    # The sweep's horizon is derived from cadences in use and can collapse
    # (a downgrade to `immediate` takes it back to 48h); the ceiling is what
    # the sweep spares rows up to, so flooring here on the same constant
    # guarantees the drain SEES everything the sweep left alive. It also means
    # one horizon query per poll instead of two full scans whose values were
    # not guaranteed equal.
    retention_hours = _CADENCE_RETENTION_MAX_HOURS
    query_params = {
        "emailable_types": list(_LEGACY_PASS_EMAILABLE),
        "live_only_types": list(LIVE_ONLY_EVENT_TYPES),
        "per_event_types": list(_PER_EVENT_EMAILABLE),
        "meeting_types": list(_MEETING_PER_EVENT_EMAILABLE),
        "committee_keyed_types": list(COMMITTEE_KEYED_EVENT_TYPES),
        "retention_hours": retention_hours,
        **_CADENCE_WINDOW_PARAMS,
    }

    # Everything except due-ness, shared verbatim between the drain SELECT and
    # the "anything left?" EXISTS below, so the clock check can never drift
    # from the batch it is judging.
    user_source = f"""
                FROM alert_events e
                JOIN users u ON u.id = e.user_id
                JOIN bills b ON b.id = e.bill_id
                JOIN sessions s ON s.id = b.session_id
                WHERE e.dispatched_at IS NULL
                  AND e.created_at >= (SELECT started_at FROM alert_email_policy WHERE id = 1)
                  AND NOT EXISTS (SELECT 1 FROM alert_email_cancellations c WHERE c.event_id = e.id)
                  AND {LEGACY_OWNED_SQL}
                  AND e.bill_id IS NOT NULL
                  AND NOT bill_is_hidden(e.bill_id)
                  AND e.user_id IS NOT NULL
                  AND u.email_enabled = true
                  AND u.email IS NOT NULL
                  -- Unsubscribe, same send-time gate as the immediate passes.
                  -- It rides `user_source`, which is shared verbatim with the
                  -- "anything left?" EXISTS below, so a suppressed
                  -- subscriber's rows also stop counting as work outstanding
                  -- and can't hold their cadence clock open forever.
                  AND {_NOT_SUPPRESSED_SQL.format(col="u.email")}
                  -- Union of what pass A and the user topic_match digest would
                  -- have sent this user: every emailable type, same per-type
                  -- preference, same bill-liveness suppression.
                  AND e.event_type = ANY(:emailable_types)
                  -- Cadence and opt-in in one predicate, as in the immediate
                  -- passes. `off` never drains, `immediate` already rode them.
                  AND {_USER_CADENCE} NOT IN ('off', 'immediate')
                  AND e.created_at >= now() - make_interval(hours => :retention_hours)
                  AND NOT (
                        b.disposition <> 'pending'
                        AND e.event_type = ANY(:live_only_types)
                      )
    """
    tenant_source = f"""
                FROM alert_events e
                JOIN tenant_watch_settings tws ON tws.tenant_key = e.tenant_key
                    AND tws.superseded_at IS NULL
                LEFT JOIN bills b ON b.id = e.bill_id
                LEFT JOIN sessions s ON s.id = b.session_id
                WHERE e.dispatched_at IS NULL
                  AND e.created_at >= (SELECT started_at FROM alert_email_policy WHERE id = 1)
                  AND NOT EXISTS (SELECT 1 FROM alert_email_cancellations c WHERE c.event_id = e.id)
                  AND {LEGACY_OWNED_SQL}
                  AND e.tenant_key IS NOT NULL
                  AND (e.bill_id IS NULL OR NOT bill_is_hidden(e.bill_id))
                  AND tws.notify_cadence <> 'immediate'
                  AND e.created_at >= now() - make_interval(hours => :retention_hours)
                  -- The union of the three tenant passes' row shapes, spelled
                  -- out branch by branch so none of them can widen by accident.
                  AND (
                        -- Bill-keyed / committee-keyed per-event fan-out.
                        (
                          (
                            e.bill_id IS NOT NULL
                            OR e.event_type = ANY(:committee_keyed_types)
                          )
                          AND e.event_type = ANY(:per_event_types)
                          AND NOT (
                                b.disposition <> 'pending'
                                AND e.event_type = ANY(:live_only_types)
                              )
                        )
                        -- Meeting-keyed (bill-less) document fan-out.
                        OR (e.bill_id IS NULL AND e.event_type = ANY(:meeting_types))
                        -- topic_match digest: bill-keyed or document-sourced,
                        -- no liveness gate (it isn't a live-only type).
                        OR e.event_type = 'topic_match'
                      )
    """
    # Due-ness is read per BUCKET out of the JSONB clock map, the row's own
    # cadence naming the key — the same shape as `subscriber_due` below, for
    # the same reason: with cadence per type an account can be mid-window on
    # `daily` and mid-window on `weekly` at once. A missing key is NULL, which
    # reads as never sent and therefore due now, the same "fail toward
    # delivering" choice a NULL timestamp column already made.
    user_due = f"""
                  AND (
                        (u.email_digest_clocks->>{_USER_CADENCE}) IS NULL
                        OR now()
                           - (u.email_digest_clocks->>{_USER_CADENCE})::timestamptz
                           >= {_due_interval_sql(_USER_CADENCE)}
                      )
    """
    tenant_due = f"""
                  AND (
                        tws.notify_last_digest_at IS NULL
                        OR now() - tws.notify_last_digest_at
                           >= {_due_interval_sql("tws.notify_cadence")}
                      )
    """

    # ── Third source: email-only subscribers (story 3.5) ──────────────────
    # Their cadence is a MAP, so this source buckets by CADENCE, not by
    # subscriber. One subscriber can be `daily` on agendas and `weekly` on
    # amendments, which means two independent windows and two independent
    # clocks (`last_digest_at` is a per-cadence map for exactly this reason).
    # The rest is the tenant source verbatim: same row shapes, same retention
    # floor, same liveness gate.
    subscriber_source = f"""
                FROM alert_events e
                JOIN email_subscribers sub ON sub.tenant_key = e.tenant_key
                LEFT JOIN bills b ON b.id = e.bill_id
                LEFT JOIN sessions s ON s.id = b.session_id
                {_SUBSCRIBER_GATES}
                  AND {_SUBSCRIBER_CADENCE} NOT IN ('off', 'immediate')
                  AND e.created_at >= now() - make_interval(hours => :retention_hours)
                {_SUBSCRIBER_ROW_SHAPES}
    """
    # Due-ness is read per BUCKET out of the JSONB clock map: the row's own
    # cadence names the key. A missing key is NULL, which reads as never sent
    # and therefore due now — the same "fail toward delivering" choice the
    # other two sources make with a NULL timestamp column.
    subscriber_due = f"""
                  AND (
                        (sub.last_digest_at->>{_SUBSCRIBER_CADENCE}) IS NULL
                        OR now()
                           - (sub.last_digest_at->>{_SUBSCRIBER_CADENCE})::timestamptz
                           >= {_due_interval_sql(_SUBSCRIBER_CADENCE)}
                      )
    """

    # ONE query per recipient population, not one per subscriber: the due-ness
    # predicate rides the join, so a due subscriber with no pending events
    # never appears and a subscriber who isn't due contributes no rows.
    user_rows = (
        await db.execute(
            text(
                f"""
                SELECT e.id, e.payload, e.created_at, e.event_type, e.bill_id,
                       u.id AS user_id, u.email, u.clerk_user_id,
                       {_USER_CADENCE} AS row_cadence,
                       b.bill_id AS bill_number, b.chamber, b.title, b.plain_caption,
                       b.status, b.last_action_date,
                       s.code AS session_code
                {user_source}
                {user_due}
                ORDER BY e.created_at
                LIMIT 500
                FOR UPDATE OF e SKIP LOCKED
                """
            ),
            query_params,
        )
    ).all()

    tenant_rows = (
        await db.execute(
            text(
                f"""
                SELECT e.id, e.payload, e.created_at, e.event_type, e.tenant_key,
                       e.subscription_item_id, e.bill_id,
                       tws.notify_emails, tws.notify_clerk_user_ids,
                       tws.notify_event_types,
                       b.bill_id AS bill_number, b.chamber, b.title, b.plain_caption,
                       b.status, b.last_action_date,
                       s.code AS session_code
                {tenant_source}
                {tenant_due}
                ORDER BY e.created_at
                LIMIT 500
                FOR UPDATE OF e SKIP LOCKED
                """
            ),
            query_params,
        )
    ).all()

    subscriber_rows = (
        await db.execute(
            text(
                f"""
                SELECT e.id, e.payload, e.created_at, e.event_type, e.bill_id,
                       sub.id AS subscriber_id, sub.email,
                       {_SUBSCRIBER_CADENCE} AS row_cadence,
                       b.bill_id AS bill_number, b.chamber, b.title, b.plain_caption,
                       b.status, b.last_action_date,
                       s.code AS session_code
                {subscriber_source}
                {subscriber_due}
                ORDER BY e.created_at
                LIMIT 500
                FOR UPDATE OF e SKIP LOCKED
                """
            ),
            query_params,
        )
    ).all()

    if not user_rows and not tenant_rows and not subscriber_rows:
        return 0, 0, 0, start_attempts

    # Amendment triage for the whole bucket: one lookup, not one per row.
    triage = await load_amendment_triage(db, [*user_rows, *tenant_rows, *subscriber_rows])

    by_recipient: dict[str, list[dict]] = {}
    row_recipients: dict[Any, set[str]] = {}
    # Which addresses each subscriber's own items went to — the clock advances
    # only when all of them landed.
    #
    # `users` and `email_subscribers` are keyed on (id, cadence), not on id:
    # both store a cadence per type, so one person has one clock per BUCKET and
    # their `daily` bucket may complete while their `weekly` one is still
    # mid-window. Tenants keep a single key because their cadence is a scalar.
    user_recipients: dict[tuple[Any, str], set[str]] = {}
    tenant_recipients: dict[str, set[str]] = {}
    subscriber_recipients: dict[tuple[Any, str], set[str]] = {}
    retired = 0
    skipped_no_email = 0
    # Rows this batch could not turn into a send and that stay undispatched:
    # a blank address, or a payload `_normalize_or_skip` dropped. They still
    # satisfy the drain's own predicates, so the "anything left?" check below
    # would read them as work outstanding and hold the clock — forever, for a
    # row that fails to normalize every poll, which silently downgrades that
    # subscriber's cadence to per-poll delivery until the row ages out. Skipping
    # them here costs those rows their own delivery only, exactly as the
    # immediate passes already leave an unnormalizable row behind.
    stuck_row_ids: set[Any] = set()

    settings = get_settings()
    plan = _EmailPlanGate()
    mutes = _BillMuteGate()
    for row in user_rows:
        # Lowercased to match tenant recipients, so someone who both tracks a
        # bill and belongs to a due tenant gets ONE digest, not two.
        email = (row.email or "").strip().lower()
        if not email:
            # Belt and braces with the query's `u.email IS NOT NULL`, exactly
            # as pass A does it: a whitespace-only address would otherwise be
            # "sent" to "" every poll and burn a Resend throttle slot.
            skipped_no_email += 1
            stuck_row_ids.add(row.id)
            continue
        # The person's plan: without email alerts the row is retired unsent,
        # exactly like an address off the allowlist. Unknown waits a poll.
        allowed = await plan.allows(None, row.clerk_user_id)
        if allowed is None:
            stuck_row_ids.add(row.id)
            continue
        if (
            not allowed
            or not _alert_email_allowed(settings, email)
            # The person muted this bill (one tap): retired unsent.
            or await mutes.user_muted(db, row.clerk_user_id, row)
        ):
            await db.execute(
                text("UPDATE alert_events SET dispatched_at = now() WHERE id = :id"),
                {"id": row.id},
            )
            retired += 1
            continue
        item = _normalize_or_skip(row, triage.get(row.id))
        if item is None:
            stuck_row_ids.add(row.id)
            continue
        by_recipient.setdefault(email, []).append(item)
        row_recipients.setdefault(row.id, set()).add(email)
        user_recipients.setdefault((row.user_id, row.row_cadence), set()).add(email)

    cache: dict[tuple[str, str], list[str]] = {}
    gate = ListAlertGate()
    for row in tenant_rows:
        key = (row.tenant_key, row.event_type)
        if key in cache:
            recipients = cache[key]
        else:
            recipients = await _resolve_tenant_recipients(
                db,
                row.notify_emails,
                row.notify_clerk_user_ids,
                row.notify_event_types,
                row.event_type,
            )
            cache[key] = recipients
        # The watch list's own alert setting (workers/list_alerts.py): a list
        # set to Off, or to stages or campuses this event misses, retires it.
        if recipients and not await gate.allows(db, row):
            recipients = []
        # Members who muted this bill in the workspace hear nothing of it.
        if recipients:
            recipients = await mutes.drop_muted(db, row.tenant_key, row, recipients)
        # The plan of the workspace that owns the notify list. Unknown waits a poll.
        if recipients:
            allowed = await plan.allows(row.tenant_key, None)
            if allowed is None:
                stuck_row_ids.add(row.id)
                continue
            if not allowed:
                recipients = []
        recipients = [r for r in recipients if _alert_email_allowed(settings, r)]
        if not recipients:
            # Same zero-recipient path as the immediate passes: retire it
            # (stamped, no send) rather than let it starve the batch forever.
            await db.execute(
                text("UPDATE alert_events SET dispatched_at = now() WHERE id = :id"),
                {"id": row.id},
            )
            retired += 1
            continue
        item = _normalize_or_skip(row, triage.get(row.id))
        if item is None:
            stuck_row_ids.add(row.id)
            continue
        for r in recipients:
            by_recipient.setdefault(r, []).append(item)
        row_recipients.setdefault(row.id, set()).update(recipients)
        tenant_recipients.setdefault(row.tenant_key, set()).update(recipients)

    for row in subscriber_rows:
        # Lowercased to match the other two sources, so an address that is both
        # a subscriber and a tenant recipient gets ONE digest, not two. Merging
        # across sources is already the rule here and it stays the rule: a
        # person cares that they got one email, not which table sent it.
        email = (row.email or "").strip().lower()
        if not email:
            skipped_no_email += 1
            stuck_row_ids.add(row.id)
            continue
        if not _alert_email_allowed(settings, email):
            await db.execute(
                text("UPDATE alert_events SET dispatched_at = now() WHERE id = :id"),
                {"id": row.id},
            )
            retired += 1
            continue
        item = _normalize_or_skip(row, triage.get(row.id))
        if item is None:
            stuck_row_ids.add(row.id)
            continue
        by_recipient.setdefault(email, []).append(item)
        row_recipients.setdefault(row.id, set()).add(email)
        subscriber_recipients.setdefault(
            (row.subscriber_id, row.row_cadence), set()
        ).add(email)

    recipient_ok, attempts = await _send_digest_batches(
        db, by_recipient, row_recipients, start_attempts=start_attempts)

    # Advance a subscriber's clock only when NOTHING of theirs is left inside
    # the drain window — every row they were owed is now stamped. That covers
    # both ways a batch can leave REAL work behind (the 500 cap, a row another
    # poll holds locked) with one rule instead of a global cap flag, which let
    # one noisy subscriber hold every other due subscriber's clock. Holding the
    # clock keeps them due, so the remainder drains on the next poll rather than
    # waiting out another window. Rows in `stuck_row_ids` are excluded: they are
    # not work this drain can ever complete, so counting them would hold the
    # clock every poll for as long as they live.
    stuck_ids = list(stuck_row_ids)
    for (uid, cadence), recips in user_recipients.items():
        if not (recips and all(recipient_ok.get(r, False) for r in recips)):
            continue
        # Narrowed to ONE bucket, like the subscriber loop below. A `weekly`
        # row still pending must not hold the `daily` clock, or an account that
        # is weekly on anything would silently lose its daily roundup for as
        # long as that row sits there.
        remaining = await db.execute(
            text(
                f"SELECT 1 {user_source} AND u.id = :uid "
                f"AND {_USER_CADENCE} = :cad "
                "AND e.id <> ALL(CAST(:stuck AS uuid[])) LIMIT 1"
            ),
            {**query_params, "uid": uid, "cad": cadence, "stuck": stuck_ids},
        )
        if remaining.first() is not None:
            continue
        # jsonb_set creates the key when it is missing, which is the normal
        # case for a bucket's first drain.
        await db.execute(
            text(
                "UPDATE users "
                "SET email_digest_clocks = jsonb_set("
                "      email_digest_clocks, ARRAY[:cad], to_jsonb(now())"
                "    ) "
                "WHERE id = :id"
            ),
            {"cad": cadence, "id": uid},
        )
    for tenant_key, recips in tenant_recipients.items():
        if not (recips and all(recipient_ok.get(r, False) for r in recips)):
            continue
        remaining = await db.execute(
            text(
                f"SELECT 1 {tenant_source} AND e.tenant_key = :tk "
                "AND e.id <> ALL(CAST(:stuck AS uuid[])) LIMIT 1"
            ),
            {**query_params, "tk": tenant_key, "stuck": stuck_ids},
        )
        if remaining.first() is not None:
            continue
        await db.execute(
            text(
                "UPDATE tenant_watch_settings SET notify_last_digest_at = now() "
                "WHERE tenant_key = :tenant_key"
            ),
            {"tenant_key": tenant_key},
        )
    for (subscriber_id, cadence), recips in subscriber_recipients.items():
        if not (recips and all(recipient_ok.get(r, False) for r in recips)):
            continue
        # Same rule as the two sources above — advance only when nothing of
        # theirs is left inside the drain window — narrowed to ONE bucket. A
        # `weekly` row still pending must not hold the `daily` clock, or a
        # subscriber who is weekly on anything would silently lose their daily
        # roundup for as long as that row sits there.
        remaining = await db.execute(
            text(
                f"SELECT 1 {subscriber_source} AND sub.id = :sid "
                f"AND {_SUBSCRIBER_CADENCE} = :cad "
                "AND e.id <> ALL(CAST(:stuck AS uuid[])) LIMIT 1"
            ),
            {
                **query_params,
                "sid": subscriber_id,
                "cad": cadence,
                "stuck": stuck_ids,
            },
        )
        if remaining.first() is not None:
            continue
        # jsonb_set creates the key when it is missing, which is the normal
        # case for a bucket's first drain.
        await db.execute(
            text(
                "UPDATE email_subscribers "
                "SET last_digest_at = jsonb_set("
                "      last_digest_at, ARRAY[:cad], to_jsonb(now())"
                "    ), "
                "    updated_at = now() "
                "WHERE id = :sid"
            ),
            {"cad": cadence, "sid": subscriber_id},
        )

    if skipped_no_email:
        logger.info(
            "notifier: cadence drain skipped %d row(s) with a blank address",
            skipped_no_email,
        )
    sent = sum(1 for ok in recipient_ok.values() if ok)
    failed = sum(1 for ok in recipient_ok.values() if not ok)
    return sent, retired, failed, attempts


async def dispatch_pending_alerts(db: AsyncSession) -> None:
    """Send one immediate digest per address, then any due cadence digest.

    A transaction lock serializes the account, tenant and subscriber sources.
    No operator replay or historical outbox drain belongs in this path.

    Every pass here selects only events the legacy notifier owns
    (`alert_router_cutover.LEGACY_OWNED_SQL`): an event created while the
    notification router owns delivery, or one the router's ledger already
    holds, is never selected, so it can never be mailed twice. The rule is read
    from the database, not from ALERT_ROUTER_ENABLED, so it holds in every
    service that calls this (the ArkLeg ingester and the vote ingester alike).
    While the router has never been turned on it excludes nothing.
    """
    settings = get_settings()
    locked = await db.scalar(text("SELECT pg_try_advisory_xact_lock(52704321)"))
    if not locked:
        return
    await _retire_stale_events(db, await _retention_hours(db, settings.alert_dispatch_floor_hours))
    if not settings.resend_api_key or not settings.email_link_secret:
        logger.error("notifier: sending disabled; Resend key or email link signing key missing")
        await db.commit()
        return
    _, _, _, attempts = await dispatch_immediate_digests(db)
    await dispatch_cadence_digests(db, start_attempts=attempts)
    await db.commit()


async def dispatch_immediate_digests(db: AsyncSession) -> tuple[int, int, int, int]:
    """Collect every recipient source before sending, including keyword matches."""
    settings = get_settings()
    rows = (
        await db.execute(
            text(f"""
        SELECT e.*, u.email, u.clerk_user_id AS user_clerk_id,
               b.bill_id AS bill_number, b.chamber, b.title, b.plain_caption,
               b.status, b.last_action_date, b.disposition, s.code AS session_code,
               tws.notify_emails, tws.notify_clerk_user_ids, tws.notify_event_types,
               sub.email AS subscriber_email
        FROM alert_events e
        LEFT JOIN users u ON u.id = e.user_id
        LEFT JOIN bills b ON b.id = e.bill_id
        LEFT JOIN sessions s ON s.id = b.session_id
        LEFT JOIN tenant_watch_settings tws ON tws.tenant_key = e.tenant_key
             AND tws.superseded_at IS NULL
        LEFT JOIN email_subscribers sub ON sub.tenant_key = e.tenant_key
        WHERE e.dispatched_at IS NULL
                  AND e.created_at >= (SELECT started_at FROM alert_email_policy WHERE id = 1)
                  AND NOT EXISTS (SELECT 1 FROM alert_email_cancellations c WHERE c.event_id = e.id)
          AND e.created_at >= now() - make_interval(hours => :floor_hours)
          AND {LEGACY_OWNED_SQL}
          AND {_NOT_HIDDEN_SQL}
          AND e.event_type = ANY(:types)
          AND NOT (coalesce(b.disposition, 'pending') <> 'pending'
                   AND e.event_type = ANY(:live_types))
          AND (
             (u.email_enabled AND u.email IS NOT NULL
              AND {_USER_CADENCE} = 'immediate'
              AND {_NOT_SUPPRESSED_SQL.format(col="u.email")})
             OR (u.email_enabled AND u.email IS NOT NULL
                 AND e.event_type = ANY(:hot_types)
                 AND {_USER_CADENCE} IN ('daily', 'weekly')
                 AND {_NOT_SUPPRESSED_SQL.format(col="u.email")}
                 AND {_HOT_BILL_SQL})
             OR (tws.notify_cadence = 'immediate')
             OR (sub.confirmed_at IS NOT NULL AND {_SUBSCRIBER_CADENCE} = 'immediate'
                 AND {_NOT_SUPPRESSED_SQL.format(col="sub.email")})
          )
        ORDER BY e.created_at, e.id
        LIMIT 1000
        FOR UPDATE OF e SKIP LOCKED
    """),
            {
                "floor_hours": settings.alert_dispatch_floor_hours,
                "types": list(_LEGACY_PASS_EVENT_TYPES),
                "live_types": list(LIVE_ONLY_EVENT_TYPES),
                "hot_types": list(HOT_BILL_IMMEDIATE_TYPES),
            },
        )
    ).all()
    by_recipient: dict[str, list[dict]] = {}
    row_recipients: dict[Any, set[str]] = {}
    retired = 0
    triage = await load_amendment_triage(db, rows)
    gate = ListAlertGate()
    plan = _EmailPlanGate()
    mutes = _BillMuteGate()
    for row in rows:
        # The plan behind the mail (none for an email-only subscriber). Without
        # email alerts the row is retired unsent; unknown waits a poll.
        allowed: bool | None = True
        if row.user_id is not None:
            recipients = [normalize_email(row.email)]
            allowed = await plan.allows(None, row.user_clerk_id)
            # The person muted this bill (one tap): retired unsent.
            if await mutes.user_muted(db, row.user_clerk_id, row):
                recipients = []
        elif row.subscriber_email:
            recipients = [normalize_email(row.subscriber_email)]
        else:
            recipients = await _resolve_tenant_recipients(
                db,
                row.notify_emails,
                row.notify_clerk_user_ids,
                row.notify_event_types,
                row.event_type,
            )
            if recipients and not await gate.allows(db, row):
                recipients = []
            # Members who muted this bill in the workspace hear nothing of it.
            if recipients:
                recipients = await mutes.drop_muted(db, row.tenant_key, row, recipients)
            if recipients:
                allowed = await plan.allows(row.tenant_key, None)
        if allowed is None:
            continue
        if not allowed:
            recipients = []
        recipients = [r for r in recipients if r and _alert_email_allowed(settings, r)]
        if not recipients:
            await db.execute(
                text("UPDATE alert_events SET dispatched_at = now() WHERE id = :id"), {"id": row.id}
            )
            retired += 1
            continue
        item = _normalize_or_skip(row, triage.get(row.id))
        if item is None:
            continue
        for recipient in recipients:
            by_recipient.setdefault(recipient, []).append(item)
        row_recipients[row.id] = set(recipients)
    outcomes, attempts = await _send_digest_batches(db, by_recipient, row_recipients)
    return sum(outcomes.values()), retired, sum(not ok for ok in outcomes.values()), attempts


async def _send_digest_batches(
    db: AsyncSession,
    by_recipient: dict[str, list[dict]],
    row_recipients: dict[Any, set[str]],
    *,
    start_attempts: int = 0,
) -> tuple[dict[str, bool], int]:
    settings = get_settings()
    render_failed = set()
    # Persist immutable messages BEFORE contacting Resend. A retry reuses the
    # same body and provider idempotency key even if newer events arrive.
    for recipient, items in sorted(by_recipient.items()):
        event_ids = [eid for eid, recips in row_recipients.items() if recipient in recips]
        already = set(
            (
                await db.execute(
                    text(
                        "SELECT event_id FROM alert_email_receipts WHERE recipient = :recipient AND event_id = ANY(:ids)"
                    ),
                    {"recipient": recipient, "ids": event_ids},
                )
            ).scalars()
        )
        fresh = [(eid, item) for eid, item in zip(event_ids, items, strict=False) if eid not in already]
        if not fresh:
            continue
        try:
            rendered = _render_digest([item for _, item in fresh], recipient)
        except Exception:
            logger.exception("notifier: digest rendering failed; no message queued")
            render_failed.add(recipient)
            continue
        if rendered is None:
            continue
        subject, html, text_body = rendered
        batch_id = await db.scalar(
            text("""
            INSERT INTO alert_email_batches(recipient, subject, html_body, text_body)
            VALUES (:recipient, :subject, :html, :text) RETURNING id
        """),
            {"recipient": recipient, "subject": subject, "html": html, "text": text_body},
        )
        for event_id, _ in fresh:
            await db.execute(
                text("""
                INSERT INTO alert_email_receipts(event_id, recipient, batch_id)
                VALUES (:event_id, :recipient, :batch_id)
            """),
                {"event_id": event_id, "recipient": recipient, "batch_id": batch_id},
            )
    await db.commit()
    attempts = start_attempts
    # Resend retains idempotency keys for 24h. After 23h, leave an uncertain
    # batch quarantined for inspection rather than risk replaying it.
    quarantined = await db.scalar(
        text(
            "SELECT count(*) FROM alert_email_batches WHERE sent_at IS NULL AND created_at < now() - interval '23 hours'"
        )
    )
    if quarantined:
        logger.error(
            "notifier: %d uncertain email batches quarantined; inspect delivery status, never replay automatically",
            quarantined,
        )
    batches = (
        await db.execute(
            text("""
        SELECT * FROM alert_email_batches
        WHERE sent_at IS NULL AND created_at >= now() - interval '23 hours'
          AND EXISTS (SELECT 1 FROM alert_email_receipts r WHERE r.batch_id = alert_email_batches.id AND r.event_id = ANY(:eligible_ids))
        ORDER BY created_at LIMIT 200 FOR UPDATE SKIP LOCKED
    """),
            {"eligible_ids": list(row_recipients)},
        )
    ).all()
    for batch in batches:
        batch_events = (
            (
                await db.execute(
                    text("SELECT event_id FROM alert_email_receipts WHERE batch_id = :id"),
                    {"id": batch.id},
                )
            )
            .scalars()
            .all()
        )
        if not all(batch.recipient in row_recipients.get(eid, set()) for eid in batch_events):
            continue
        if await is_suppressed(db, batch.recipient):
            continue
        if not _alert_email_allowed(settings, batch.recipient):
            logger.info(
                "notifier: held queued batch %s to %s (not on ALERT_EMAIL_ONLY_TO)",
                batch.id,
                batch.recipient,
            )
            continue
        if attempts:
            await asyncio.sleep(_RESEND_MIN_INTERVAL_S)
        attempts += 1
        ok = await _send_alert_email(
            settings,
            batch.recipient,
            batch.subject,
            batch.html_body,
            batch.text_body,
            idempotency_key=f"stategov-alerts/{batch.id}",
        )
        if ok:
            await db.execute(
                text("UPDATE alert_email_batches SET sent_at = now() WHERE id = :id"),
                {"id": batch.id},
            )
    # Partial tenant failure never repeats an already successful recipient.
    await db.execute(
        text("""
        UPDATE alert_events e SET dispatched_at = now()
        WHERE e.dispatched_at IS NULL
                  AND e.created_at >= (SELECT started_at FROM alert_email_policy WHERE id = 1)
                  AND NOT EXISTS (SELECT 1 FROM alert_email_cancellations c WHERE c.event_id = e.id)
          AND EXISTS (SELECT 1 FROM alert_email_receipts r WHERE r.event_id = e.id)
          AND NOT EXISTS (
              SELECT 1 FROM alert_email_receipts r JOIN alert_email_batches b ON b.id = r.batch_id
              WHERE r.event_id = e.id AND b.sent_at IS NULL)
    """)
    )
    outcomes = {}
    for recipient in by_recipient:
        event_ids = [eid for eid, recips in row_recipients.items() if recipient in recips]
        outcomes[recipient] = recipient not in render_failed and not await db.scalar(
            text("""
            SELECT EXISTS (
                SELECT 1 FROM alert_email_receipts r JOIN alert_email_batches b ON b.id = r.batch_id
                WHERE r.recipient = :recipient AND r.event_id = ANY(:ids) AND b.sent_at IS NULL)
        """),
            {"recipient": recipient, "ids": event_ids},
        )
    return outcomes, attempts
