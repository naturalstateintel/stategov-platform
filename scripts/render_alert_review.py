"""Render offline samples through the production email renderer. Never sends mail."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
from types import SimpleNamespace

# Review-only signatures cannot unsubscribe a production address.
os.environ["EMAIL_LINK_SECRET"] = "offline-review-only-not-a-production-key"
os.environ["WEB_BASE_URL"] = "https://app.stategov.io"

from legtrack_platform.workers import notifier


def samples():
    now = dt.datetime(2027, 1, 8, 16, tzinfo=dt.UTC)
    notifier._now_utc = lambda: now
    shared = {
        "meeting_id": "sample-meeting",
        "committee_name": "House Public Health",
        "meeting_date": "2027-01-09T15:00:00Z",
        "location": "Room 130",
        "agenda_pdf_url": "https://www.arkleg.state.ar.us/",
        "document_label": "Committee handout",
        "document_url": "https://www.arkleg.state.ar.us/",
    }
    payloads = {
        "status_changed": {"new_disposition": "enacted", "last_action_date": now.isoformat()},
        "hearing_scheduled": shared,
        "amendment_filed": {"amendment_number": "1", "chamber": "H", "filed_date": "2027-01-08"},
        "agenda_changed": {**shared, "change": "removed"},
        "agenda_amendment": {
            **shared,
            "amendment_number": "2",
            "chamber": "H",
            "filed_date": "2027-01-08",
        },
        "vote_recorded": {
            "chamber": "H",
            "yeas": 71,
            "nays": 18,
            "result": "passed",
            "vote_date": now.isoformat(),
            "action_description": "Read the third time and passed.",
            "action_date": now.isoformat(),
        },
        "important_action": {
            "label": "Referred to House Judiciary",
            "action_id": "sample-action",
            "action_description": "Re-referred to the House Committee on Judiciary.",
            "action_date": now.isoformat(),
        },
        "topic_match": {"matched_terms": ["housing", "medicaid"], "introduced_date": "2027-01-08"},
        "agenda_published": shared,
        "agenda_revised": shared,
        "recommended_for_study": {"last_action_date": now.isoformat()},
        "document_added": shared,
        "document_removed": shared,
        "document_revised": shared,
    }
    assert set(payloads) == set(notifier.SUBSCRIBABLE_EVENT_TYPES)
    rows = []
    for i, (kind, payload) in enumerate(payloads.items()):
        billless = kind.startswith("document_") or kind in notifier.COMMITTEE_KEYED_EVENT_TYPES
        rows.append(
            SimpleNamespace(
                id=kind,
                event_type=kind,
                payload=payload,
                bill_number=None if billless else f"HB{1001 + i}",
                session_code="2027R",
                chamber="H",
                title=(
                    "AN ACT CONCERNING MEDICAID ELIGIBILITY",
                    "AN ACT TO EXPAND BEHAVIORAL HEALTH SERVICES",
                    "AN ACT CONCERNING RURAL HEALTH CLINICS",
                    "AN ACT CONCERNING HOUSING ASSISTANCE",
                    "AN ACT CONCERNING COMMUNITY MENTAL HEALTH CENTERS",
                    "AN ACT CONCERNING SCHOOL HEALTH SERVICES",
                    "AN ACT CONCERNING MEDICAL RECORDS",
                    "AN ACT CONCERNING HOUSING AND MEDICAID SERVICES",
                )[i % 8],
                status=None,
                last_action_date=now,
                created_at=now,
            )
        )
    return rows


def render(output: Path):
    output.mkdir(parents=True, exist_ok=True)
    rows = samples()
    messages = [(r.event_type, notifier._render_email(r, "admin@example.org")) for r in rows]
    doc = SimpleNamespace(
        **{
            **vars(rows[7]),
            "bill_number": None,
            "payload": {
                **rows[-1].payload,
                "source": "meeting_document",
                "matched_terms": ["behavioral health"],
            },
        }
    )
    messages.append(("document_topic_match", notifier._render_email(doc, "admin@example.org")))
    messages.append(
        (
            "poll_digest",
            notifier._render_digest(
                [notifier._digest_item(r) for r in rows[:8]], "admin@example.org"
            ),
        )
    )
    data = []
    for kind, (subject, body, plain) in messages:
        (output / f"{kind}.html").write_text(body)
        (output / f"{kind}.txt").write_text(plain)
        data.append({"type": kind, "subject": subject, "html": body, "text": plain})
    payload = json.dumps(data).replace("<", "\\u003c")
    page = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light"><title>StateGov email review</title><style>
:root{color-scheme:only light}
*{box-sizing:border-box}body{font:15px/1.5 'Helvetica Neue',Arial,sans-serif;color:#14161A;background:#F1F1F4;margin:0;padding:32px 20px}main{max-width:960px;margin:auto}.brand{display:flex;align-items:center;gap:8px;font-size:24px;font-weight:700;letter-spacing:-1px}.brand img{width:42px;height:42px;border-radius:7px}header{display:flex;justify-content:space-between;align-items:center;gap:20px}header span{font-size:13px;color:#5E6570}h1{font-size:36px;letter-spacing:-1.2px;line-height:1.1;margin:32px 0 12px}.note{max-width:650px;color:#5E6570;margin:0 0 24px}a{color:#8B3A1E;text-underline-offset:3px}label{display:block;font-size:13px;font-weight:700;margin-bottom:8px}select,button{font:inherit;min-height:44px;padding:10px 14px;border:1px solid #D9DEE4;border-radius:7px;background:#fff;color:#14161A}select{max-width:100%;width:100%}button{cursor:pointer}button[aria-pressed=true]{background:#14161A;border-color:#14161A;color:#fff}button:focus-visible,select:focus-visible{outline:3px solid #8B3A1E;outline-offset:3px}nav{display:flex;gap:8px;flex-wrap:wrap;margin:16px 0 24px}.envelope{padding:20px 24px;background:#fff;border:1px solid #E6E9ED;border-radius:10px;margin:16px auto;max-width:720px}.sender{font-size:14px;color:#5E6570}.sender b{color:#14161A}.subject{font-size:20px;line-height:1.3;font-weight:700;margin:8px 0}.preview{font-size:13px;color:#5E6570}iframe{display:block;width:100%;height:1000px;border:0}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#fff;padding:24px;border:1px solid #E6E9ED;border-radius:8px;font:14px/1.6 monospace}small{font-size:13px;color:#5E6570}#frame-wrap{max-width:720px;margin:auto}#frame-wrap.phone{max-width:375px}footer{border-top:1px solid #D9DEE4;margin-top:32px;padding-top:20px}footer p{margin:8px 0}.links{display:flex;gap:20px;flex-wrap:wrap}@media(max-width:600px){body{padding:20px 12px}h1{font-size:30px}header{align-items:flex-start}.envelope{padding:16px}nav{gap:6px}button{padding:10px}}
</style></head><body><main><header><div class="brand"><img src="https://stategov.io/apple-touch-icon.png" alt="">StateGov</div><span>Email review<br>November 5, 2026</span></header><h1>A clearer read on what changed.</h1><p class="note">Illustrative samples from the production renderer. Light backgrounds, darker text, and larger body type. Choose an alert, check the phone view, or read its plain-text counterpart. This page never sends email.</p><label for="type">Preview an email</label><select id="type"></select><nav aria-label="Preview controls"><button id="desktop" aria-pressed="true">Desktop</button><button id="phone" aria-pressed="false">Phone</button><button id="plain" aria-pressed="false">Plain text</button><button id="images" aria-pressed="false">Images blocked</button></nav><div class="envelope"><div class="sender"><b>StateGov</b> &lt;noreply@stateleg.com&gt;</div><div class="subject" id="subject"></div><div class="preview">To: admin@example.org · Illustrative sample</div></div><div id="frame-wrap"><iframe id="email" title="Rendered email" sandbox="allow-same-origin"></iframe></div><pre id="text" hidden></pre><footer><div class="links"><a href="before-after.html">Before and after</a><a href="explore-v2.html">Three design directions</a></div><p><small>16 samples cover every emailable event type, document keyword matches, and an eight-change digest.</small></p><p><small>The sender retains the verified stateleg.com domain. Offline unsubscribe signatures cannot change production preferences. Browser previews do not certify Gmail, Outlook, or Apple Mail rendering.</small></p></footer></main><script>
const samples=PAYLOAD,select=document.getElementById('type'),frame=document.getElementById('email');let imagesBlocked=false;
for(const [i,s]of samples.entries()){const o=document.createElement('option');o.value=i;const label=s.type.replaceAll('_',' ');o.textContent=label[0].toUpperCase()+label.slice(1);select.append(o)}
function resize(){if(frame.contentDocument)frame.style.height=(frame.contentDocument.documentElement.scrollHeight+8)+'px'}
frame.onload=()=>{resize();for(const img of frame.contentDocument.images)img.onload=resize};window.addEventListener('resize',()=>{frame.style.height='300px';resize()});
function show(){const s=samples[+select.value];document.getElementById('subject').textContent=s.subject;frame.style.height='300px';frame.srcdoc=imagesBlocked?s.html.replaceAll(/<img[^>]*>/g,''):s.html;document.getElementById('text').textContent=s.text}select.onchange=show;
function mode(name){for(const id of ['desktop','phone','plain'])document.getElementById(id).setAttribute('aria-pressed',String(id===name));document.getElementById('frame-wrap').className=name==='phone'?'phone':'';document.getElementById('frame-wrap').hidden=name==='plain';document.getElementById('text').hidden=name!=='plain';frame.style.height='300px';resize()}
for(const id of ['desktop','phone','plain'])document.getElementById(id).onclick=()=>mode(id);

document.getElementById('images').onclick=()=>{imagesBlocked=!imagesBlocked;document.getElementById('images').setAttribute('aria-pressed',String(imagesBlocked));show()};
frame.style.colorScheme='light';select.value=samples.length-1;show();
</script></body></html>""".replace("PAYLOAD", payload)
    (output / "index.html").write_text(page)
    print(f"{len(messages)} samples: {output / 'index.html'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    render(parser.parse_args().output)
