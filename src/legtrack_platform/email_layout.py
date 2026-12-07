"""An organization's email layout: the frame its report emails go out in.

Most organizations have none, and their report emails are one plain column.
An organization with a row in `org_email_layouts` gets its own frame instead.
The only kind so far is "sidebar": a colored column on the left with the firm
name, its people (photo, name, title, phone) and its logo, the report on the
right, and a bar across the bottom with the address and a link. On a phone the
column stacks above the report.

Rows are set by hand for an organization that asked for one; nothing in the
API writes them. The layout is stored as JSON and cleaned on every read
(`clean`), so a bad row draws a plainer email, never broken or unsafe HTML.
Images and links must be https:// addresses. Report emails are white-label:
point them at the organization's own site, not at StateGov.

stategov-one app/components/reports.js draws the same frame around the
report's Email view (R.mailFrame); keep the two in step.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

FONT = "Montserrat, Arial, Helvetica, sans-serif"
BODY_FONT = "Arial, Helvetica, sans-serif"
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_URL = re.compile(r"^https://[^\s\"'<>\\]{1,490}$")

# Stacks the column above the report on narrow screens. Mail clients that drop
# <style> show the two columns side by side, which still reads.
HEAD = (
    "<style>@media only screen and (max-width:620px){"
    ".sg-outer{padding:0!important}"
    ".sg-wrap{width:100%!important;max-width:100%!important}"
    ".sg-side,.sg-main{display:block!important;width:auto!important}"
    ".sg-main{padding:24px 20px!important}"
    "}</style>"
)


def _s(v: Any, n: int) -> str:
    return re.sub(r"\s+", " ", v).strip()[:n] if isinstance(v, str) else ""


def _hex(v: Any, default: str) -> str:
    return v if isinstance(v, str) and _HEX.match(v) else default


def _url(v: Any) -> str:
    return v if isinstance(v, str) and _URL.match(v) else ""


def clean(raw: Any) -> dict | None:
    """The layout with every field checked, or None when it is not one we can draw."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict) or raw.get("kind") != "sidebar":
        return None
    people = []
    for p in (raw.get("people") or [])[:6]:
        if isinstance(p, dict) and _s(p.get("name"), 80):
            people.append(
                {
                    "name": _s(p.get("name"), 80),
                    "title": _s(p.get("title"), 80),
                    "phone": _s(p.get("phone"), 40),
                    "photo": _url(p.get("photo")),
                }
            )
    logo = raw.get("logo") if isinstance(raw.get("logo"), dict) else {}
    link = raw.get("link") if isinstance(raw.get("link"), dict) else {}
    href = _url(link.get("href"))
    return {
        "kind": "sidebar",
        "color": _hex(raw.get("color"), "#143e2a"),
        "accent": _hex(raw.get("accent"), "#c9a646"),
        "firm": [x for x in (_s(f, 40) for f in (raw.get("firm") or [])[:4]) if x],
        "people": people,
        "logo": {"src": _url(logo.get("src")), "alt": _s(logo.get("alt"), 80)},
        "footer": _s(raw.get("footer"), 200),
        "link": {"href": href, "text": _s(link.get("text"), 80) if href else ""},
    }


async def load(db: AsyncSession, owner: str) -> dict | None:
    row = (
        await db.execute(
            text("SELECT layout FROM org_email_layouts WHERE tenant_key = :tk"), {"tk": owner}
        )
    ).first()
    return clean(row.layout) if row else None


def frame(layout: dict, inner: str) -> str:
    """The report body `inner` inside the organization's frame."""
    e = lambda s: html.escape(s, quote=True)  # noqa: E731
    color = layout["color"]
    txt = f"font-family:{FONT};color:#ffffff"
    sub = f"font-family:{FONT};color:#d7e2dc;font-size:12px;line-height:17px"
    side = []
    if layout["firm"]:
        side.append(
            f'<div style="{txt};font-size:22px;font-weight:bold;line-height:28px;letter-spacing:.5px">'
            + "<br>".join(e(x) for x in layout["firm"])
            + "</div>"
            '<table role="presentation" align="center" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'<td width="70" style="border-bottom:3px solid {layout["accent"]};font-size:1px;line-height:1px;padding-top:12px">&nbsp;</td>'
            "</tr></table>"
        )
    for p in layout["people"]:
        photo = (
            f'<img src="{e(p["photo"])}" width="120" height="120" alt="{e(p["name"])}" '
            'style="display:block;margin:0 auto 10px;width:120px;height:120px;border:0">'
            if p["photo"]
            else ""
        )
        side.append(
            f'<div style="padding-top:30px">{photo}'
            f'<div style="{txt};font-size:14px;font-weight:bold;line-height:19px">{e(p["name"])}</div>'
            + (f'<div style="{sub}">{e(p["title"])}</div>' if p["title"] else "")
            + (f'<div style="{sub}">{e(p["phone"])}</div>' if p["phone"] else "")
            + "</div>"
        )
    if layout["logo"]["src"]:
        side.append(
            f'<div style="padding-top:40px"><img src="{e(layout["logo"]["src"])}" width="110" '
            f'alt="{e(layout["logo"]["alt"])}" style="display:block;margin:0 auto;width:110px;height:auto;border:0"></div>'
        )
    bits = [e(layout["footer"])] if layout["footer"] else []
    if layout["link"]["href"]:
        bits.append(
            f'<a href="{e(layout["link"]["href"])}" style="color:#ffffff;text-decoration:none">'
            f"{e(layout['link']['text'] or layout['link']['href'])}</a>"
        )
    foot = (
        f'<tr><td colspan="2" align="center" style="background:{color};padding:12px 24px;{txt};font-size:13px;line-height:18px">'
        + "&nbsp;&nbsp;|&nbsp;&nbsp;".join(bits)
        + "</td></tr>"
        if bits
        else ""
    )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f4f4f2">'
        '<tr><td class="sg-outer" align="center" style="padding:24px 12px">'
        '<table class="sg-wrap" role="presentation" width="800" cellpadding="0" cellspacing="0" border="0" '
        'style="width:100%;max-width:800px;background:#ffffff">'
        f'<tr><td class="sg-side" width="210" valign="top" align="center" style="background:{color};padding:36px 16px 28px 16px">'
        + "".join(side)
        + f'</td><td class="sg-main" valign="top" style="padding:36px 40px 28px 40px;font-family:{BODY_FONT}">'
        + inner
        + "</td></tr>"
        + foot
        + "</table></td></tr></table>"
    )
