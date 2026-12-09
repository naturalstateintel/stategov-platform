"""Operator alert for hearings stuck at "Video pending".

A hearing the live service heard gets a provisional transcript about a minute
after it ends (media module, live_provisional.py). The recording itself comes
later: the VPS downloader posts it to the media API (/internal/hearings/ready),
which turns the provisional row into the archive hearing with a video. When that
post never comes, the app shows the transcript with "Video pending" and nobody is
told. On Dec 4, 2026 two hearings sat that way for four days.

This watch reads the media API's public hearing list each pass and emails the
operator about every hearing that has a transcript, no video, and has been that
way longer than VIDEO_SLA_HOURS (2 by default), counted from when the media
module last changed its status (the provisional publish, about when it ended).
Each stuck hearing is listed once, then again every VIDEO_SLA_REPEAT_HOURS while
it stays stuck; video_sla_alerts keeps the ledger and marks a hearing resolved
when its video lands. A hearing whose date is older than
VIDEO_SLA_LOOKBACK_DAYS is never alerted on.

It also counts the speaker-ID gap of each stuck hearing from its public
transcript: how many diarized voices, and how many transcript segments, carry
no speaker name. A provisional transcript has none by design (speaker ID runs on
the archive recording), so the count says how much naming waits on the video.
A transcript that cannot be read shows as unknown, never as zero.

On by default (VIDEO_SLA_ALERT_ENABLED). It sends only with RESEND_API_KEY and a
recipient: VIDEO_SLA_ALERT_TO, else FEEDBACK_DIGEST_TO, else OPS_ALERT_EMAIL.
ORG_MAIL_KILL stops it. Operator mail: it goes straight to Resend like the
feedback digest and the quarantine nag, never through org_mail/send.py. A pass
holds its own advisory lock, and Resend gets an Idempotency-Key per hearing set
and repeat window.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from html import escape
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ..config import Settings, get_settings
from .feedback_digest import Post, clean, recipients, resend_post, sanitize_error

logger = logging.getLogger("video_sla_watch")

# Distinct from org_mail, the feedback digest, the reminders and the nag.
LOCK_ID = 0x0F1D_E05A
DEFAULT_MEDIA_API = "http://localhost:8001"
LIST_PAGE = 200
MAX_LISTED = 50

Fetch = Callable[[Settings], Awaitable[list[dict[str, Any]]]]


@dataclass(frozen=True)
class SpeakerGap:
    """Unnamed speech in one hearing's public transcript."""

    voices: int
    unnamed_voices: int
    segments: int
    unnamed_segments: int

    def label(self) -> str:
        if self.voices:
            return f"{self.unnamed_voices} of {self.voices} voices"
        return f"{self.unnamed_segments} of {self.segments} segments"


FetchGaps = Callable[[Settings, Sequence[str]], Awaitable[dict[str, SpeakerGap | None]]]
# Transcript reads per pass, and at once (each is one hearing's segments).
GAP_READS = 20
GAP_CONCURRENCY = 4


def speaker_gap(transcript: dict[str, Any]) -> SpeakerGap:
    """Count unnamed voices and segments in a media transcript payload. A voice
    (diarization label) is unnamed when none of its segments has a speaker."""
    segs = [x for x in transcript.get("segments") or [] if isinstance(x, dict)]
    named_labels: set[str] = set()
    labels: set[str] = set()
    unnamed = 0
    for seg in segs:
        label = seg.get("diarization_label")
        named = bool(seg.get("speaker"))
        unnamed += not named
        if isinstance(label, str) and label:
            labels.add(label)
            if named:
                named_labels.add(label)
    return SpeakerGap(
        voices=len(labels),
        unnamed_voices=len(labels - named_labels),
        segments=len(segs),
        unnamed_segments=unnamed,
    )


@dataclass(frozen=True)
class Rendered:
    subject: str
    text: str
    html: str


def alert_recipients(settings: Settings) -> list[str]:
    return recipients(
        settings.video_sla_alert_to or settings.feedback_digest_to or settings.ops_alert_email
    )


def _parse_time(v: Any) -> datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _parse_day(v: Any) -> date | None:
    try:
        return date.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        return None


def pending_since(h: dict[str, Any]) -> datetime | None:
    """When the hearing's transcript-without-video state began: the media
    module's last status change, else the end of the hearing's day (Central
    noon of the next day, a safe upper bound when nothing better is known)."""
    t = _parse_time(h.get("ingest_status_at"))
    if t is not None:
        return t
    d = _parse_day(h.get("date"))
    if d is None:
        return None
    return datetime(d.year, d.month, d.day, 18, 0, tzinfo=UTC) + timedelta(days=1)


def video_pending(h: dict[str, Any]) -> bool:
    """A hearing the app shows as "Video pending": a transcript, no video."""
    if not h.get("has_transcript"):
        return False
    if "has_video" in h:
        return not h.get("has_video")
    # An older media API without has_video: a provisional transcript never has one.
    return bool(h.get("transcript_provisional")) or h.get("ingest_status") == "provisional"


def stuck(hearings: Sequence[dict[str, Any]], now: datetime, settings: Settings) -> list[dict[str, Any]]:
    """The hearings past the SLA, oldest first."""
    sla = timedelta(hours=max(0.1, settings.video_sla_hours))
    floor = (now - timedelta(days=max(1, settings.video_sla_lookback_days))).date()
    out = []
    for h in hearings:
        if not video_pending(h):
            continue
        d = _parse_day(h.get("date"))
        if d is not None and d < floor:
            continue
        since = pending_since(h)
        if since is None or now - since < sla:
            continue
        out.append({**h, "_since": since})
    out.sort(key=lambda x: x["_since"])
    return out


def age(since: datetime, now: datetime) -> str:
    mins = max(0, int((now - since).total_seconds() // 60))
    hours, mins = divmod(mins, 60)
    if hours < 24:
        return f"{hours} h {mins} min" if hours else f"{mins} min"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def gap_summary(rows: Sequence[dict[str, Any]]) -> str:
    """One sentence on the counted speaker-ID gap across the listed hearings."""
    gaps = [r.get("_gap") for r in rows]
    known = [g for g in gaps if isinstance(g, SpeakerGap)]
    unknown = len(gaps) - len(known)
    if not known:
        return "Speaker-ID gap is unknown: no transcript could be read to count missing speaker names."
    voices = sum(g.voices for g in known)
    unnamed_v = sum(g.unnamed_voices for g in known)
    segs = sum(g.segments for g in known)
    unnamed_s = sum(g.unnamed_segments for g in known)
    out = (
        f"Speaker-ID gap: {unnamed_v} of {voices} voices and {unnamed_s} of {segs} "
        f"transcript segments have no speaker names"
    )
    if unknown:
        out += f" ({unknown} transcript{'s' if unknown != 1 else ''} could not be read)"
    return out + "."


def render(rows: Sequence[dict[str, Any]], now: datetime, settings: Settings) -> Rendered:
    n = len(rows)
    oldest = age(rows[0]["_since"], now)
    noun = "hearing" if n == 1 else "hearings"
    subject = f"[Action needed] {n} {noun} stuck at Video pending (oldest {oldest})"
    sla = settings.video_sla_hours
    lead = (
        f"{n} {noun} ended with a transcript but still have no video after more than "
        f"{sla:g} hours. The archive recording never reached the media API "
        "(/internal/hearings/ready), so the app shows Video pending and speaker ID "
        "cannot run. Check the VPS video downloader for these SLIQ recordings. "
        + gap_summary(rows[:MAX_LISTED])
    )
    t = [lead, ""]
    h = [
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111;">',
        f'<p style="font-size:16px;font-weight:bold;color:#b00020;margin:0 0 8px;">{escape(subject)}</p>',
        f'<p style="margin:0 0 12px;">{escape(lead)}</p>',
        '<table cellpadding="6" cellspacing="0" border="1" '
        'style="border-collapse:collapse;border-color:#ddd;font-size:13px;">',
        '<tr style="background:#f5f5f5;text-align:left;"><th>Hearing</th><th>Date</th>'
        "<th>SLIQ id</th><th>Status</th><th>Pending for</th><th>Unnamed speakers</th></tr>",
    ]
    for i, r in enumerate(rows[:MAX_LISTED], start=1):
        title = clean(r.get("title") or "Untitled hearing", 160)
        day = clean(r.get("date") or "", 12)
        sliq = clean(r.get("sliq_content_id") or "", 20)
        status = clean(r.get("ingest_status") or "", 20)
        held = age(r["_since"], now)
        gap = r.get("_gap")
        unnamed = gap.label() if isinstance(gap, SpeakerGap) else "unknown"
        t.append(
            f"{i}. {title} ({day}), SLIQ {sliq or 'unknown'}, {status}, pending {held}, "
            f"unnamed speakers {unnamed}"
        )
        t.append(f"   hearing id {r.get('hearing_id')}")
        h.append(
            f"<tr><td>{escape(title)}<br><span style=\"color:#555;\">{escape(str(r.get('hearing_id')))}</span></td>"
            f"<td>{escape(day)}</td><td>{escape(sliq)}</td><td>{escape(status)}</td>"
            f"<td>{escape(held)}</td><td>{escape(unnamed)}</td></tr>"
        )
    if n > MAX_LISTED:
        t.append(f"(+{n - MAX_LISTED} more, not listed.)")
    every = settings.video_sla_repeat_hours
    t += ["", f"This repeats every {every:g} hours while a hearing stays stuck."]
    h.append("</table>")
    h.append(
        f'<p style="color:#555;margin:12px 0 0;">This repeats every {every:g} hours while a '
        "hearing stays stuck.</p></div>"
    )
    return Rendered(subject=subject, text="\n".join(t) + "\n", html="".join(h))


async def fetch_hearings(settings: Settings) -> list[dict[str, Any]]:
    """The media API's newest hearings, every state. Raises on a failed read."""
    base = (settings.media_api_url or DEFAULT_MEDIA_API).rstrip("/")
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(
            f"{base}/api/modules/media/hearings",
            params={"limit": LIST_PAGE, "jurisdiction": "ALL"},
            headers={"Accept": "application/json", "User-Agent": "stategov-video-sla/1"},
        )
        r.raise_for_status()
        body = r.json()
    rows = body.get("hearings") if isinstance(body, dict) else None
    return [x for x in rows or [] if isinstance(x, dict) and x.get("hearing_id")]


async def fetch_speaker_gaps(settings: Settings, hearing_ids: Sequence[str]) -> dict[str, SpeakerGap | None]:
    """Each hearing's speaker-ID gap from its public transcript; None on a failed read."""
    base = (settings.media_api_url or DEFAULT_MEDIA_API).rstrip("/")
    gate = asyncio.Semaphore(GAP_CONCURRENCY)
    out: dict[str, SpeakerGap | None] = {}

    async with httpx.AsyncClient(timeout=20.0) as client:

        async def one(hid: str) -> None:
            async with gate:
                try:
                    r = await client.get(
                        f"{base}/api/modules/media/hearings/{hid}/transcript",
                        headers={"Accept": "application/json", "User-Agent": "stategov-video-sla/1"},
                    )
                    r.raise_for_status()
                    body = r.json()
                    out[hid] = speaker_gap(body if isinstance(body, dict) else {})
                except Exception as exc:
                    logger.warning("video sla watch: transcript read failed for %s: %s", hid, sanitize_error(exc))
                    out[hid] = None

        await asyncio.gather(*(one(h) for h in hearing_ids))
    return out


def due(ledger: dict[str, dict[str, Any]], rows: Sequence[dict[str, Any]], now: datetime, settings: Settings) -> bool:
    every = timedelta(hours=max(0.5, settings.video_sla_repeat_hours))
    for r in rows:
        row = ledger.get(str(r["hearing_id"]))
        last = row.get("last_notified_at") if row else None
        if last is None or row.get("resolved_at") is not None or now - last >= every - timedelta(minutes=1):
            return True
    return False


def idempotency_key(rows: Sequence[dict[str, Any]], now: datetime, settings: Settings) -> str:
    every = max(0.5, settings.video_sla_repeat_hours) * 3600
    state = ",".join(sorted(str(r["hearing_id"]) for r in rows)) + f"@{int(now.timestamp() // every)}"
    return "video-sla:" + hashlib.sha256(state.encode()).hexdigest()[:32]


async def run_watch(
    conn: AsyncConnection,
    settings: Settings,
    now: datetime | None = None,
    *,
    fetch: Fetch | None = None,
    post: Post | None = None,
    fetch_gaps: FetchGaps | None = None,
) -> dict[str, Any]:
    if not settings.video_sla_alert_enabled:
        return {}
    to = alert_recipients(settings)
    if not to or not settings.resend_api_key:
        logger.info("video sla watch: no recipient or no Resend key; nothing sent")
        return {}
    if settings.org_mail_kill:
        return {}
    now = now or datetime.now(UTC)
    got = (await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_ID})).scalar()
    await conn.commit()
    if not got:
        return {}
    try:
        try:
            hearings = await (fetch or fetch_hearings)(settings)
        except Exception as exc:
            logger.warning("video sla watch: media API read failed: %s", sanitize_error(exc))
            return {"status": "media_unavailable"}
        rows = stuck(hearings, now, settings)
        stuck_ids = {str(r["hearing_id"]) for r in rows}
        # A hearing in the ledger whose video has landed is resolved.
        listed_ok = [
            str(h["hearing_id"]) for h in hearings if not video_pending(h) and str(h["hearing_id"]) not in stuck_ids
        ]
        if listed_ok:
            await conn.execute(
                text(
                    "UPDATE video_sla_alerts SET resolved_at = :now "
                    "WHERE hearing_id = ANY(:ids) AND resolved_at IS NULL"
                ),
                {"now": now, "ids": listed_ok},
            )
            await conn.commit()
        if not rows:
            return {"status": "none_stuck"}
        ledger = {
            r["hearing_id"]: dict(r)
            for r in (
                await conn.execute(
                    text("SELECT * FROM video_sla_alerts WHERE hearing_id = ANY(:ids)"),
                    {"ids": sorted(stuck_ids)},
                )
            ).mappings()
        }
        if not due(ledger, rows, now, settings):
            return {"status": "not_due", "stuck": len(rows)}
        listed = [str(x["hearing_id"]) for x in rows[:GAP_READS]]
        try:
            gaps = await (fetch_gaps or fetch_speaker_gaps)(settings, listed)
        except Exception as exc:
            logger.warning("video sla watch: speaker gap read failed: %s", sanitize_error(exc))
            gaps = {}
        rows = [{**x, "_gap": gaps.get(str(x["hearing_id"]))} for x in rows]
        r = render(rows, now, settings)
        payload = {
            "from": f"{settings.resend_from_name or 'StateGov'} <{settings.resend_from_email}>",
            "to": to,
            "subject": r.subject,
            "html": r.html,
            "text": r.text,
        }
        try:
            ok, rid, err = await (post or resend_post)(payload, idempotency_key(rows, now, settings), settings)
        except Exception as exc:
            ok, rid, err = False, None, f"{type(exc).__name__}: {exc}"
        if not ok:
            logger.warning("video sla watch: send failed: %s", sanitize_error(err))
            return {"status": "failed", "stuck": len(rows)}
        for x in rows:
            await conn.execute(
                text(
                    """
                    INSERT INTO video_sla_alerts
                        (hearing_id, title, hearing_date, ingest_status, first_seen_at,
                         last_notified_at, notify_count)
                    VALUES (:id, :t, :d, :s, :now, :now, 1)
                    ON CONFLICT (hearing_id) DO UPDATE SET
                        title = EXCLUDED.title, ingest_status = EXCLUDED.ingest_status,
                        last_notified_at = EXCLUDED.last_notified_at,
                        notify_count = video_sla_alerts.notify_count + 1, resolved_at = NULL
                    """
                ),
                {"id": str(x["hearing_id"]), "t": x.get("title"), "d": _parse_day(x.get("date")),
                 "s": x.get("ingest_status"), "now": now},
            )
        await conn.commit()
        logger.info("video sla watch: alerted on %d hearing(s)", len(rows))
        return {"status": "sent", "stuck": len(rows), "resend_id": rid}
    finally:
        await conn.rollback()
        await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_ID})
        await conn.commit()


async def run_pass(settings: Settings | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    from ..db import engine

    settings = settings or get_settings()
    if not settings.video_sla_alert_enabled:
        return {}
    async with engine().connect() as conn:
        return await run_watch(conn, settings, now)
