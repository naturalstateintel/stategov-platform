"""Meeting video into the hearing pipeline (spec answer 3), behind DOCKET_VIDEO_PIPELINE.

    python -m legtrack_platform.docket.video --dry-run         # list what would run
    python -m legtrack_platform.docket.video                   # run up to DOCKET_VIDEO_MAX_PER_RUN
    python -m legtrack_platform.docket.video --meeting-id ID   # run one meeting
    python -m legtrack_platform.docket.video --recap-only      # re-write recaps after a prompt change

One meeting at a time:

1. Pick a held meeting with a matched YouTube video and no transcript yet,
   meetings whose minutes have not posted first (the recap fills that gap).
2. Download the audio with yt-dlp and transcribe it locally with whisper.cpp.
   Nothing here pays per minute, so a run can never bulk-spend on transcription.
3. Register the meeting with the media module as a hearing (jurisdiction
   LOCAL, transcript_source external) and import the transcript, so it sits in
   the same pipeline as legislative hearings. The media worker never matches
   LOCAL speakers against legislator voice profiles.
4. Write a short recap from the transcript only. It goes through the same
   deterministic fact check as item summaries (every number, count, vote word
   and name must be in the transcript) and then a second model's check. A
   rejected recap is not stored. A stored one is labeled "From the meeting video".

The recap never names a person: the transcript is machine-made and mishears
names. Outcomes still come only from minutes and agendas.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import shutil
import tempfile
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from ..config import get_settings
from ..db import sessionmaker
from .models import LocalBody, LocalMeeting
from .parsing import CHICAGO
from .store import sha256 as _sha
from .summarize import _chat, _clean, problems

log = logging.getLogger(__name__)

LABEL = "From the meeting video"
HEARING_PREFIX = "docket-yt-"
JURISDICTION = "LOCAL"
MAX_TRANSCRIPT_WORDS = 60_000
DOWNLOAD_TIMEOUT = 30 * 60
TRANSCRIBE_TIMEOUT = 4 * 60 * 60
# Only meetings this recent are picked automatically; older ones already have minutes.
LOOKBACK = timedelta(days=120)

RECAP_PROMPT = """You write a short plain-English recap of a local government meeting for residents.

Use ONLY the machine transcript of the meeting video you are given. It is
machine-made, has no punctuation or capitals in places, and mishears words.

Rules:
- State only what the transcript shows happened. No reasons, effects, or background it does not state.
- Never name a person. Use a role only when the transcript makes it plain ("the mayor", "a resident").
- Say an item passed or failed only when the transcript plainly records the result for
  that item (for example "motion carries" or "all in favor ... motion passes"). Give a vote
  count only if the transcript says the count. Otherwise say the body discussed or heard it.
- An ordinance read for a first or second reading has not passed. Say it was read, and
  say it passed only if the transcript records a final vote on it.
- Routine business (prayer, pledge, roll call, approving earlier minutes) is not worth a
  sentence. Spend the recap on the matters residents would care about.
- Use dollar amounts and ordinance or resolution numbers only when the transcript says them clearly.
- Skip anything you are unsure the transcript says. Leaving a topic out is better than guessing.
- 3 to 6 short sentences. Call the body by the name you are given. No em dashes.
  Do not start with "This meeting" or "The meeting".

Return JSON: {"recap": "..."}"""

RECAP_VERIFY_PROMPT = """You check a recap of a local government meeting against the meeting's machine transcript.

1. Split the recap into its factual claims. For each claim, copy the shortest passage of the
   transcript that supports it, word for word (3 to 40 words). Use null when no passage does.
2. List real errors: a claim that misstates the transcript, such as an outcome it does not
   record for that item, a passed vote for an ordinance only read, a count it does not state,
   a wrong amount, number, place or subject, an invented reason or effect, or a person's name.
   Do not list rewording, simplification, omission, or anything you find acceptable.

Return JSON: {"claims": [{"claim": "...", "quote": "..." or null}], "errors": ["..."]}"""


def _squash(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9$%]+", " ", s.lower()).split())


def check_claims(checked: dict, transcript: str) -> list[str]:
    """Problems with a verifier reply: errors it found, or claims without a real quote.

    Every quote must appear in the transcript (ignoring case and punctuation), so a
    claim is only kept when the model can point at the words that support it.
    """
    claims, errors = checked.get("claims"), checked.get("errors")
    if not isinstance(claims, list) or not claims or not isinstance(errors, list):
        return ["verifier reply was not in the expected shape"]
    out = [f"verifier: {e}" for e in errors]
    haystack = _squash(transcript)
    for c in claims:
        claim = str((c or {}).get("claim") or "")[:120] if isinstance(c, dict) else str(c)[:120]
        quote = c.get("quote") if isinstance(c, dict) else None
        if not quote:
            out.append(f"no supporting quote: {claim}")
        elif _squash(str(quote)) not in haystack:
            out.append(f"quote not in transcript: {claim}")
    return out


class VideoUnavailableError(Exception):
    """The video cannot be downloaded (private, removed, or blocked)."""


# ---------------------------------------------------------------------------
# Picking meetings
# ---------------------------------------------------------------------------


async def candidates(
    db: AsyncSession, today: date, limit: int, meeting_id: uuid.UUID | None = None
) -> list[tuple[LocalMeeting, LocalBody]]:
    q = select(LocalMeeting, LocalBody).join(LocalBody, LocalBody.id == LocalMeeting.body_id)
    if meeting_id is not None:
        q = q.where(LocalMeeting.id == meeting_id, LocalMeeting.video.is_not(None))
    else:
        q = (
            q.where(
                LocalMeeting.video.is_not(None),
                LocalMeeting.video["transcript_status"].astext.in_(("none", "queued")),
                LocalMeeting.meeting_date < today,
                LocalMeeting.meeting_date >= today - LOOKBACK,
                LocalMeeting.status.is_distinct_from("cancelled"),
            )
            .order_by(
                case((LocalMeeting.minutes_source_id.is_(None), 0), else_=1),
                LocalMeeting.meeting_date.desc(),
            )
            .limit(limit)
        )
    return list((await db.execute(q)).tuples())


# ---------------------------------------------------------------------------
# Audio and transcript
# ---------------------------------------------------------------------------


async def _run(args: list[str], timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "timed out"
    return proc.returncode or 0, out.decode("utf-8", "replace")


async def download_audio(video_id: str, work: Path) -> Path:
    """16 kHz mono WAV of the video's audio track."""
    m4a = work / f"{video_id}.m4a"
    # The default player client with a JS runtime (deno) works as of yt-dlp
    # 2026.08; the android_vr "-f 18" path the MS worker used now needs a PO token.
    code, out = await _run(
        [
            "yt-dlp",
            "--quiet",
            "--no-warnings",
            "-f",
            "bestaudio[ext=m4a]/bestaudio",
            "-o",
            str(m4a),
            "--",
            video_id,
        ],
        DOWNLOAD_TIMEOUT,
    )
    if code != 0 or not m4a.exists():
        if "not available" in out or "Private video" in out:
            raise VideoUnavailableError(out.strip().splitlines()[-1][:300] if out.strip() else "")
        raise RuntimeError(f"yt-dlp failed: {out.strip()[-300:]}")
    wav = work / f"{video_id}.wav"
    code, out = await _run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(m4a),
            "-ar",
            "16000",
            "-ac",
            "1",
            str(wav),
        ],
        DOWNLOAD_TIMEOUT,
    )
    if code != 0:
        raise RuntimeError(f"ffmpeg failed: {out.strip()[-300:]}")
    return wav


def whisper_prompt(body: LocalBody) -> str:
    """Spelling hints for the transcriber: the body's own name and place, nothing else."""
    return f"{body.name} meeting. Arkansas."


async def transcribe(wav: Path, *, bin_path: str, model: str, prompt: str) -> dict:
    out_base = wav.with_suffix("")
    code, out = await _run(
        [
            bin_path,
            "-m",
            model,
            "-l",
            "en",
            "--prompt",
            prompt,
            "-oj",
            "-of",
            str(out_base),
            "-np",
            str(wav),
        ],
        TRANSCRIBE_TIMEOUT,
    )
    path = out_base.with_suffix(".json")
    if code != 0 or not path.exists():
        raise RuntimeError(f"whisper failed: {out.strip()[-300:]}")
    return json.loads(path.read_text(encoding="utf-8", errors="replace"))


# Whisper fills long silence (the pre-roll before a meeting starts) with stock
# phrases such as "Thank you." or "We'll be right back." stretched over a whole
# 30-second window. Real speech that long has far more words.
SILENCE_MS = 20_000
SILENCE_MAX_WORDS = 6


def segments_from_whisper(data: dict) -> list[dict]:
    """whisper.cpp JSON to media transcript segments (no speaker labels)."""
    out: list[dict] = []
    for row in data.get("transcription") or []:
        text = " ".join(str(row.get("text") or "").split())
        offsets = row.get("offsets") or {}
        start, end = int(offsets.get("from") or 0), int(offsets.get("to") or 0)
        if not text or (text.startswith("[") and text.endswith("]")):
            continue  # empty or a non-speech tag like "[BLANK_AUDIO]"
        if end - start >= SILENCE_MS and len(text.split()) <= SILENCE_MAX_WORDS:
            continue  # a phrase made up over silence
        out.append({"idx": len(out), "start_ms": start, "end_ms": end, "text": text})
    return out


def transcript_text(segments: list[dict]) -> str:
    words = " ".join(s["text"] for s in segments).split()
    return " ".join(words[:MAX_TRANSCRIPT_WORDS])


# ---------------------------------------------------------------------------
# Media module
# ---------------------------------------------------------------------------


def hearing_key(video_id: str) -> str:
    return f"{HEARING_PREFIX}{video_id}"


async def register_and_import(
    client: httpx.AsyncClient,
    *,
    base: str,
    token: str,
    meeting: LocalMeeting,
    body: LocalBody,
    segments: list[dict],
) -> str:
    """Create (or find) the media hearing and replace its transcript. Returns its id."""
    video = meeting.video or {}
    key = hearing_key(video["video_id"])
    headers = {"Authorization": f"Bearer {token}"}
    resp = await client.post(
        f"{base}/internal/hearings/ready",
        headers=headers,
        json={
            "arkleg_hearing_id": key,
            "title": f"{body.name}: {video.get('title_as_posted') or meeting.title_as_posted}",
            "date": meeting.meeting_date.isoformat(),
            "video_url": video["url"],
            "jurisdiction": JURISDICTION,
            "transcript_source": "external",
        },
    )
    resp.raise_for_status()
    hearing_id = resp.json()["id"]
    duration = max((s["end_ms"] for s in segments), default=0) or None
    resp = await client.post(
        f"{base}/internal/transcripts/import",
        headers=headers,
        json={"arkleg_hearing_id": key, "duration_ms": duration, "segments": segments},
    )
    resp.raise_for_status()
    return hearing_id


# ---------------------------------------------------------------------------
# Recap
# ---------------------------------------------------------------------------


def _context(body: LocalBody, meeting: LocalMeeting) -> str:
    d = meeting.meeting_date
    return f"{body.name} {d.strftime('%B')} {d.day}, {d.year}"


async def recap(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    model: str,
    verify_model: str,
    body: LocalBody,
    meeting: LocalMeeting,
    transcript: str,
) -> tuple[str | None, list[str]]:
    """(recap, problems). The recap is None whenever any check finds a problem."""
    d = meeting.meeting_date
    prompt = (
        f"Body: {body.name}\nMeeting date: {d.strftime('%B')} {d.day}, {d.year}\n\n"
        f"Machine transcript of the meeting video:\n{transcript}"
    )
    data = await _chat(client, api_key, model, RECAP_PROMPT, prompt)
    text = _clean(str(data.get("recap") or ""))
    if not text:
        return None, ["empty"]
    bad = problems(text, transcript, _context(body, meeting), decisions=True)
    if bad:
        return None, bad
    if verify_model:
        checked = await _chat(
            client,
            api_key,
            verify_model,
            RECAP_VERIFY_PROMPT,
            f"TRANSCRIPT:\n{transcript}\n\nRECAP:\n{text}",
            reasoning=True,
        )
        bad = check_claims(checked, transcript)
        if bad:
            return None, bad
    return text, []


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def _set_video(meeting: LocalMeeting, **changes) -> None:
    video = dict(meeting.video or {})
    pipeline = dict(video.get("pipeline") or {})
    pipeline.update(changes.pop("pipeline", {}))
    video.update(changes)
    video["pipeline"] = pipeline
    meeting.video = video
    flag_modified(meeting, "video")


async def process(
    db: AsyncSession,
    client: httpx.AsyncClient,
    meeting: LocalMeeting,
    body: LocalBody,
    now: datetime,
) -> str:
    settings = get_settings()
    video = meeting.video or {}
    vid = video.get("video_id")
    if not vid:
        return "no_video"
    work = Path(tempfile.mkdtemp(prefix="docket-video-"))
    try:
        try:
            wav = await download_audio(vid, work)
        except VideoUnavailableError as exc:
            _set_video(
                meeting,
                transcript_status="unavailable",
                pipeline={"error": f"video unavailable: {exc}"[:300], "at": now.isoformat()},
            )
            await db.commit()
            return "unavailable"
        data = await transcribe(
            wav,
            bin_path=settings.docket_whisper_bin,
            model=settings.docket_whisper_model,
            prompt=whisper_prompt(body),
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    segments = segments_from_whisper(data)
    if not segments:
        _set_video(meeting, pipeline={"error": "transcript was empty", "at": now.isoformat()})
        await db.commit()
        return "empty_transcript"

    hearing_id = await register_and_import(
        client,
        base=settings.media_api_url.rstrip("/"),
        token=settings.media_api_internal_token,
        meeting=meeting,
        body=body,
        segments=segments,
    )
    _set_video(
        meeting,
        transcript_status="queued",
        pipeline={
            "hearing_id": hearing_id,
            "transcriber": f"whisper.cpp {Path(settings.docket_whisper_model).name}",
            "segments": len(segments),
            "transcribed_at": now.isoformat(),
        },
    )
    await db.commit()

    return await write_recap(db, client, meeting, body, now, transcript_text(segments))


def recap_sha(text: str) -> str:
    settings = get_settings()
    return _sha(
        json.dumps(
            [
                text,
                settings.docket_summary_model,
                settings.docket_recap_verify_model,
                RECAP_PROMPT,
                RECAP_VERIFY_PROMPT,
            ]
        )
    )


async def fetch_transcript(client: httpx.AsyncClient, base: str, hearing_id: str) -> str:
    """The stored transcript, read back from the media module."""
    resp = await client.get(f"{base}/api/modules/media/hearings/{hearing_id}/transcript")
    resp.raise_for_status()
    segments = resp.json().get("segments") or []
    return transcript_text([{"text": s.get("text") or ""} for s in segments])


async def write_recap(
    db: AsyncSession,
    client: httpx.AsyncClient,
    meeting: LocalMeeting,
    body: LocalBody,
    now: datetime,
    text: str,
) -> str:
    settings = get_settings()
    hearing_id = ((meeting.video or {}).get("pipeline") or {}).get("hearing_id")
    stored, bad, failed = None, [], False
    if settings.docket_api_key:
        try:
            stored, bad = await recap(
                client,
                api_key=settings.docket_api_key,
                model=settings.docket_summary_model,
                verify_model=settings.docket_recap_verify_model,
                body=body,
                meeting=meeting,
                transcript=text,
            )
        except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as exc:
            bad, failed = [f"recap call failed: {type(exc).__name__}"], True
    else:
        bad, failed = ["no OPENROUTER_API_KEY"], True
    _set_video(
        meeting,
        transcript_status="transcribed",
        recap=(
            {"text": stored, "label": LABEL, "generated_at": now.isoformat()} if stored else None
        ),
        pipeline={
            "recap_model": settings.docket_summary_model if stored else None,
            # A failed call leaves no sha, so --recap-only tries it again.
            "recap_input_sha": None if failed else recap_sha(text),
            "recap_rejected": bad[:5] or None,
        },
    )
    await db.commit()
    log.info(
        "docket video: meeting=%s hearing=%s words=%d recap=%s problems=%s",
        meeting.id,
        hearing_id,
        len(text.split()),
        "stored" if stored else "none",
        "; ".join(bad[:3]) or "-",
    )
    return "recap" if stored else "transcript_only"


def ready_problems() -> list[str]:
    settings = get_settings()
    out = []
    if not settings.docket_video_pipeline:
        out.append("DOCKET_VIDEO_PIPELINE is off")
    if not settings.docket_whisper_model or not Path(settings.docket_whisper_model).exists():
        out.append("DOCKET_WHISPER_MODEL does not point at a whisper.cpp model file")
    if not settings.media_api_url or not settings.media_api_internal_token:
        out.append("MEDIA_API_URL or MEDIA_API_INTERNAL_TOKEN is not set")
    for tool in ("yt-dlp", "ffmpeg", settings.docket_whisper_bin):
        if shutil.which(tool) is None:
            out.append(f"{tool} is not installed")
    return out


async def recap_again(
    db: AsyncSession, client: httpx.AsyncClient, now: datetime, meeting_id: uuid.UUID | None
) -> dict[str, int]:
    """Re-write recaps from stored transcripts, only where the prompts or models changed."""
    base = get_settings().media_api_url.rstrip("/")
    q = (
        select(LocalMeeting, LocalBody)
        .join(LocalBody, LocalBody.id == LocalMeeting.body_id)
        .where(
            LocalMeeting.video["transcript_status"].astext == "transcribed",
            LocalMeeting.video["pipeline"]["hearing_id"].astext.is_not(None),
        )
    )
    if meeting_id is not None:
        q = q.where(LocalMeeting.id == meeting_id)
    stats: dict[str, int] = {}
    for meeting, body in (await db.execute(q)).tuples():
        pipe = meeting.video.get("pipeline") or {}
        text = await fetch_transcript(client, base, pipe["hearing_id"])
        if meeting_id is None and pipe.get("recap_input_sha") == recap_sha(text):
            stats["unchanged"] = stats.get("unchanged", 0) + 1
            continue
        outcome = await write_recap(db, client, meeting, body, now, text)
        stats[outcome] = stats.get(outcome, 0) + 1
    return stats


async def run_once(
    meeting_id: uuid.UUID | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    recap_only: bool = False,
) -> dict[str, int]:
    settings = get_settings()
    now = now or datetime.now(CHICAGO)
    stats: dict[str, int] = {}
    async with sessionmaker()() as db, httpx.AsyncClient(timeout=120.0) as client:
        if recap_only:
            stats = await recap_again(db, client, now, meeting_id)
            log.info("docket video recaps: %s", stats or "nothing to do")
            return stats
        picked = await candidates(db, now.date(), settings.docket_video_max_per_run, meeting_id)
        for meeting, body in picked:
            if dry_run:
                log.info(
                    "would run: %s %s %s (minutes %s)",
                    body.short_name,
                    meeting.meeting_date,
                    (meeting.video or {}).get("url"),
                    "posted" if meeting.minutes_source_id else "not posted",
                )
                stats["would_run"] = stats.get("would_run", 0) + 1
                continue
            outcome = await process(db, client, meeting, body, now)
            stats[outcome] = stats.get(outcome, 0) + 1
    log.info("docket video: %s", stats or "nothing to do")
    return stats


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--meeting-id", type=uuid.UUID)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--recap-only", action="store_true", help="re-write recaps from stored transcripts"
    )
    args = ap.parse_args()
    missing = ready_problems()
    if missing and not args.dry_run:
        raise SystemExit("docket video pipeline not run: " + "; ".join(missing))
    await run_once(args.meeting_id, args.dry_run, recap_only=args.recap_only)


if __name__ == "__main__":
    asyncio.run(main())
