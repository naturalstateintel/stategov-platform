"""The batch sheet: one HTML page listing every request in a batch, for Tal.

Each card shows the body, the custodian's office and address, the template, the
period asked for, the full text exactly as it would go out, and the sha256 of
that text. The header shows the batch hash, which is what Tal approves
(records/lock.py). The page is self-contained (no scripts, fonts or images from
anywhere) so it opens from disk or over ``tailscale serve`` on a phone.

    # a batch from the database (DATABASE_URL from environment secrets, read only)
    python -m legtrack_platform.docket.records.sheet --batch <uuid> --out sheet.html
    # every template with example values, for reviewing the wording
    python -m legtrack_platform.docket.records.sheet --sample --out templates.html

The output is deterministic for the same rows: no clock reads.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from . import lock
from .config import RecordsSettings, get_records_settings
from .templates import get_template, render


@dataclass(frozen=True)
class SheetItem:
    request_id: str
    body_name: str
    place_name: str | None
    office_title: str
    template: str
    tier: str | None
    coverage_from: date | None
    coverage_through: date | None
    meeting_dates: tuple[date, ...]
    records_described: str | None
    to_address: str | None
    subject: str
    body_text: str
    text_sha256: str
    missing: tuple[str, ...] = field(default=())
    do_not_contact: bool = False

    @property
    def ready(self) -> bool:
        return not self.missing and bool(self.to_address) and not self.do_not_contact

    @property
    def current_sha256(self) -> str:
        return lock.text_sha256(self.to_address, self.subject, self.body_text)


@dataclass(frozen=True)
class SheetBatch:
    batch_id: str
    label: str | None
    state: str
    created_at: datetime | None
    approved_sha256: str | None
    approved_by: str | None
    approved_at: datetime | None
    requester: str
    requester_confirmed: bool
    items: tuple[SheetItem, ...]

    @property
    def content_sha256(self) -> str:
        return lock.batch_sha256((i.request_id, i.current_sha256) for i in self.items)


def _e(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _day(d: date | None) -> str:
    return f"{d.strftime('%b')} {d.day}, {d.year}" if d else "not set"


def _period(item: SheetItem) -> str:
    if item.coverage_from and item.coverage_through:
        return f"{_day(item.coverage_from)} to {_day(item.coverage_through)}"
    if item.meeting_dates:
        return ", ".join(_day(d) for d in item.meeting_dates)
    if item.coverage_through:
        return f"through {_day(item.coverage_through)}"
    return "not set"


def _template_name(code: str) -> str:
    notes = get_template(code).notes
    return notes[0] if notes else code


CSS = """
:root{--bg:#f7f6f2;--card:#ffffff;--ink:#1d1d1b;--muted:#5f5e58;--line:#dcd9d0;
--ok:#1f6b3a;--okbg:#e6f2ea;--warn:#8a4b00;--warnbg:#fbefdc;--bad:#9b1c1c;--badbg:#fbe4e4;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
--sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){--bg:#151513;--card:#1f1f1c;
--ink:#ecebe6;--muted:#a9a79f;--line:#3a3934;--ok:#7fd19b;--okbg:#18301f;--warn:#f0b968;
--warnbg:#33260f;--bad:#f19a9a;--badbg:#3a1717}}
:root[data-theme="dark"]{--bg:#151513;--card:#1f1f1c;--ink:#ecebe6;--muted:#a9a79f;--line:#3a3934;
--ok:#7fd19b;--okbg:#18301f;--warn:#f0b968;--warnbg:#33260f;--bad:#f19a9a;--badbg:#3a1717}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 var(--sans)}
main{max-width:860px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:1.5rem;margin:0 0 4px}
h2{font-size:1.1rem;margin:0}
.muted{color:var(--muted)}
.hash{font-family:var(--mono);font-size:1.6rem;letter-spacing:.04em;word-break:break-all}
.full{font-family:var(--mono);font-size:.75rem;color:var(--muted);word-break:break-all}
.panel,.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:16px 0}
.pill{display:inline-block;border-radius:999px;padding:2px 10px;font-size:.8rem;font-weight:600}
.ok{background:var(--okbg);color:var(--ok)}.warn{background:var(--warnbg);color:var(--warn)}
.bad{background:var(--badbg);color:var(--bad)}
dl{display:grid;grid-template-columns:max-content 1fr;gap:4px 16px;margin:12px 0}
dt{color:var(--muted)}dd{margin:0;overflow-wrap:anywhere}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:15px/1.5 var(--sans);background:var(--bg);
border:1px solid var(--line);border-radius:8px;padding:12px;margin:12px 0 8px}
.head{display:flex;justify-content:space-between;gap:12px;align-items:baseline;flex-wrap:wrap}
"""


def render_sheet(batch: SheetBatch) -> str:
    """The batch sheet as a complete HTML page."""
    content = batch.content_sha256
    ready = sum(1 for i in batch.items if i.ready)
    total = len(batch.items)
    if batch.state == "approved" and batch.approved_sha256 == content:
        status = (
            f'<span class="pill ok">Approved</span> by {_e(batch.approved_by)}'
            f" on {_e(batch.approved_at.date() if batch.approved_at else '')}"
        )
    elif batch.state == "approved":
        status = '<span class="pill bad">Changed after approval</span> approve again'
    elif ready == total:
        status = '<span class="pill warn">Waiting for approval</span>'
    else:
        status = f'<span class="pill bad">Not ready</span> {total - ready} of {total} need fixing'
    requester = _e(batch.requester) + (
        "" if batch.requester_confirmed else ' <span class="pill warn">not confirmed</span>'
    )

    cards = []
    for n, item in enumerate(batch.items, 1):
        problems = []
        if item.do_not_contact:
            problems.append("custodian is marked do not contact")
        if not item.to_address:
            problems.append("no email address for this office")
        problems += [f"missing {m}" for m in item.missing if m != "to_address"]
        if item.current_sha256 != item.text_sha256:
            problems.append("text changed since it was hashed")
        badge = (
            '<span class="pill ok">Ready</span>'
            if item.ready and not problems
            else '<span class="pill bad">Not ready</span>'
        )
        issue = f'<p class="muted">{_e("; ".join(problems))}</p>' if problems else ""
        message = lock.message_text(item.to_address, item.subject, item.body_text)
        cards.append(
            f"""<section class="card" id="r{n}">
<div class="head"><h2>{n}. {_e(item.body_name)}</h2>{badge}</div>
{issue}<dl>
<dt>Custodian</dt><dd>{_e(item.office_title)}, {_e(item.to_address or "no address")}</dd>
<dt>Template</dt><dd>{_e(item.template)}: {_e(_template_name(item.template))}</dd>
<dt>Period</dt><dd>{_e(_period(item))}</dd>
<dt>Tier</dt><dd>{_e(item.tier or "not set")}</dd>
<dt>Why</dt><dd>{_e(item.records_described or "not given")}</dd>
</dl>
<pre>{_e(message)}</pre>
<p class="full">text sha256 {_e(item.current_sha256)}</p>
</section>"""
        )

    title = f"Records batch {lock.short(content)}"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)}</title>
<style>{CSS}</style></head>
<body><main>
<h1>Records requests{(": " + _e(batch.label)) if batch.label else ""}</h1>
<p class="muted">Batch {_e(batch.batch_id)} · {total} request{"" if total == 1 else "s"} · {ready} ready</p>
<section class="panel">
<p>{status}</p>
<p class="muted">Batch hash</p>
<p class="hash">{_e(lock.short(content))}</p>
<p class="full">{_e(content)}</p>
<p>Approving this hash approves every message below exactly as written. Any edit after approval changes the hash, and the batch has to be approved again. Nothing on this page has been sent.</p>
<p class="muted">Requester: {requester}</p>
</section>
{"".join(cards)}
</main></body></html>
"""


# ---- sources: the database, or example values for reviewing the wording ----


async def load_batch(
    db, batch_id: uuid.UUID, settings: RecordsSettings | None = None
) -> SheetBatch:
    from sqlalchemy import select

    from ..models import LocalBody, LocalJurisdiction
    from .models import RecordsBatch, RecordsCustodian, RecordsRequest

    settings = settings or get_records_settings()
    batch = await db.get(RecordsBatch, batch_id)
    if batch is None:
        raise LookupError(f"no batch {batch_id}")
    rows = (
        await db.execute(
            select(RecordsRequest, LocalBody, LocalJurisdiction, RecordsCustodian)
            .join(LocalBody, LocalBody.id == RecordsRequest.body_id)
            .join(LocalJurisdiction, LocalJurisdiction.id == LocalBody.jurisdiction_id)
            .join(RecordsCustodian, RecordsCustodian.id == RecordsRequest.custodian_id)
            .where(RecordsRequest.batch_id == batch_id)
            .order_by(RecordsRequest.drafted_at, RecordsRequest.id)
        )
    ).all()
    items = tuple(
        SheetItem(
            request_id=str(r.id),
            body_name=body.name,
            place_name=jur.name,
            office_title=cust.office_title,
            template=r.template,
            tier=r.tier,
            coverage_from=r.coverage_from,
            coverage_through=r.coverage_through,
            meeting_dates=tuple(date.fromisoformat(d) for d in r.meeting_dates),
            records_described=r.records_described,
            to_address=r.to_address,
            subject=r.subject or "",
            body_text=r.body_text or "",
            text_sha256=r.text_sha256 or "",
            missing=tuple(r.missing_fields or ()),
            do_not_contact=cust.do_not_contact,
        )
        for r, body, jur, cust in rows
    )
    return SheetBatch(
        batch_id=str(batch.id),
        label=batch.label,
        state=batch.state,
        created_at=batch.created_at,
        approved_sha256=batch.approved_sha256,
        approved_by=batch.approved_by,
        approved_at=batch.approved_at,
        requester=settings.requester,
        requester_confirmed=settings.requester_confirmed,
        items=items,
    )


def sample_batch(settings: RecordsSettings | None = None) -> SheetBatch:
    """Every template rendered for a made-up body, so the wording can be
    reviewed. Example County does not exist; example.org is a reserved domain."""
    settings = settings or get_records_settings()
    parent_subject = "Example County Quorum Court minutes for The Square"
    base = {
        "greeting": "Hi Ms. Example,",
        "body_name": "Example County Quorum Court",
        "place_name": "Example County",
        "record_name": "minutes",
        "coverage_from_text": "January 1, 2025",
        "coverage_through_text": "September 10, 2026",
        "meeting_text": "October 1, 2026",
        "parent_subject": parent_subject,
        "parent_sent_text": "October 12, 2026",
        "requester": settings.requester,
        "signer_name": settings.signer_name,
        "signer_phone": settings.signer_phone,
        "reply_to": settings.reply_to,
    }
    items = []
    for n, code in enumerate(("T1", "T2", "T3", "T4", "T5", "T6", "T7"), 1):
        out = render(code, base)
        to = "clerk@example.org"
        items.append(
            SheetItem(
                request_id=f"00000000-0000-0000-0000-{n:012d}",
                body_name="Example County Quorum Court",
                place_name="Example County",
                office_title="Example County Clerk",
                template=code,
                tier="A",
                coverage_from=date(2025, 1, 1) if code == "T1" else None,
                coverage_through=date(2026, 9, 10) if code == "T1" else date(2026, 10, 1),
                meeting_dates=() if code == "T1" else (date(2026, 10, 1),),
                records_described="Template review sample",
                to_address=to,
                subject=out.subject,
                body_text=out.body,
                text_sha256=lock.text_sha256(to, out.subject, out.body),
                missing=out.missing,
            )
        )
    return SheetBatch(
        batch_id="sample",
        label="template review (sample values, not a real batch)",
        state="open",
        created_at=None,
        approved_sha256=None,
        approved_by=None,
        approved_at=None,
        requester=settings.requester,
        requester_confirmed=settings.requester_confirmed,
        items=tuple(items),
    )


async def _from_db(batch_id: uuid.UUID) -> SheetBatch:
    from ...db import sessionmaker

    async with sessionmaker()() as db:
        return await load_batch(db, batch_id)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write a records batch sheet (HTML).")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--batch", type=uuid.UUID, help="batch id in docket_records.batches")
    src.add_argument("--sample", action="store_true", help="every template with example values")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    sheet = sample_batch() if args.sample else asyncio.run(_from_db(args.batch))
    args.out.write_text(render_sheet(sheet), encoding="utf-8")
    print(f"wrote {args.out} (batch hash {lock.short(sheet.content_sha256)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
