"""Organization mail templates: HTML and plain text for every kind.

One look for all of them, the same one the app's email preview uses
(stategov-one app/styles/tokens.css --mail-*): light paper whatever the
reader's theme, one column, type and hairlines, brass only for the mark beside
a new item. No boxes, no buttons, no images.

Every message ends with the same footer: why the reader got it, a "change how
you hear" line, the signed one-click unsubscribe link, and the postal line when
one is configured. Plain-text parts carry full URLs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from urllib.parse import quote
from zoneinfo import ZoneInfo

from ..config import get_settings
from ..email_links import unsubscribe_url
from .triage import Tag

PAPER = "#F4EFE7"
INK = "#211912"
INK2 = "#5D5244"
INK3 = "#6A5E4E"
RULE = "#E3DACB"
BRASS = "#D9A23C"
CENTRAL = ZoneInfo("America/Chicago")
PRIORITY_LABEL = {"top": "Top", "high": "High", "watch": "Watch"}
PRIORITY_RANK = {"top": 1, "high": 2, "watch": 3}
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"

S = {
    "body": f"margin:0;padding:24px 0;background:{PAPER};font-family:{FONT};color:{INK}",
    "wrap": "max-width:600px;margin:0 auto;padding:0 24px",
    "brand": f"font-size:13px;font-weight:600;letter-spacing:.02em;color:{INK3};margin:0 0 20px",
    "h1": f"font-size:22px;line-height:1.25;font-weight:600;margin:0 0 8px;color:{INK}",
    "lede": f"font-size:15px;line-height:1.5;color:{INK2};margin:0 0 24px",
    "p": f"font-size:15px;line-height:1.55;color:{INK};margin:0 0 14px;white-space:pre-wrap",
    "h2": (
        f"font-size:13px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:{INK3};"
        f"margin:24px 0 0;padding-bottom:8px;border-bottom:1px solid {RULE}"
    ),
    "row": f"padding:14px 0;border-bottom:1px solid {RULE}",
    "no": f"font-size:15px;font-weight:600;color:{INK};text-decoration:none;border-left:3px solid {BRASS};padding-left:8px",
    "no_plain": f"font-size:15px;font-weight:600;color:{INK};text-decoration:none",
    "des": f"font-size:15px;color:{INK2}",
    "title": f"font-size:15px;line-height:1.45;color:{INK};margin:6px 0 6px",
    "meta": f"font-size:13px;color:{INK3};margin:0",
    "tag": f"font-size:13px;line-height:1.45;color:{INK2};margin:0 0 6px",
    "a": f"color:{INK};font-weight:600",
    "a2": f"color:{INK3}",
    "foot": f"font-size:13px;line-height:1.5;color:{INK3};margin:28px 0 0;padding-top:12px;border-top:1px solid {RULE}",
}


# The one line that tells a teammate how sign-in works (passwordless, a code by email).
SIGNIN_CODE_LINE = "Sign in anytime with your email code at app.stategov.io."


def callout_html(text: str) -> str:
    """A quoted aside (a sender's note or question), set off with a brass rule."""
    return f'<p style="{S["p"]};border-left:3px solid {BRASS};padding-left:12px">{e(text)}</p>'


def e(v: object) -> str:
    return escape(str(v if v is not None else ""), quote=True)


def _tag_html(tag: Tag | None, style: str = "tag") -> str:
    """The amendment triage tag: '[Substantive] Dollar or appropriation change.'"""
    if tag is None:
        return ""
    summary = f" {e(tag.summary)}" if tag.summary else ""
    return f'<p style="{S[style]}"><strong>{e(tag.marker)}</strong>{summary}</p>'


def greeting(first_name: str | None) -> str:
    """"Hi Ann," or, with no real name (none, or only an email address), "Hi,"."""
    name = (first_name or "").strip()
    if not name or "@" in name:
        return "Hi,"
    return f"Hi {name},"


def sentence(text: str | None) -> str:
    """`text` ending in exactly one period: "CREDENTIALING ACT." never "ACT..".

    A title that already ends in ?, ! or a closing quote after a period keeps
    its own mark."""
    t = (text or "").rstrip()
    while t.endswith(".."):
        t = t[:-1]
    if not t:
        return ""
    if t[-1] in ".?!":
        return t
    if len(t) > 1 and t[-1] in "\"')\u201d" and t[-2] in ".?!":
        return t
    return t + "."


@dataclass
class Rendered:
    subject: str
    html: str
    text: str


@dataclass
class Footer:
    to: str
    why: str
    change_label: str
    change_url: str | None = None
    change_note: str | None = None
    # A preview is shown to whoever asked for it, not to `to`, so it must not
    # carry a credential signed for `to`. Delivery is the only path that mints one.
    preview: bool = False
    # False for mail whose reader has an account and is likely to reply: a reply
    # quotes the footer, and the signed link in it would go to someone else.
    # `change_url` is then the way out, behind sign-in.
    signed_unsubscribe: bool = True


# Stands in for the signed unsubscribe link in a preview. Not actionable.
PREVIEW_UNSUBSCRIBE = "#unsubscribe-link-added-when-sent"


def _unsub_link(f: Footer) -> str:
    return PREVIEW_UNSUBSCRIBE if f.preview else unsubscribe_url(f.to)


def app_url(path: str = "") -> str:
    """A link into the app, safe from enterprise link rewriters.

    An app route ("#/bill/2027R:HB1001", "#/amendments?list=x") is written as
    `?go=/bill/2027R:HB1001` and `?go=/amendments&list=x`: Proofpoint and
    SafeLinks rewrite "#" to "*" and the reader lands on the wrong page. The
    app's shell opens the route named in `go` before its first render, and
    hands the other query values to that route (stategov-one app/core/shell.js).
    """
    base = get_settings().org_mail_app_url or "https://app.stategov.io/"
    if not base.endswith("/"):
        base += "/"
    path = path.strip()
    if path.startswith("#"):
        return safe_app_url(path[1:], base)
    return base + path.lstrip("/")


def safe_app_url(route: str, base: str | None = None) -> str:
    """`<base>?go=/<route>[&<query>]` for an app route such as "/bill/2027R:HB1001?x=1"."""
    if base is None:
        base = get_settings().org_mail_app_url or "https://app.stategov.io/"
    if not base.endswith("/"):
        base += "/"
    route = route.strip().lstrip("#")
    path, _, query = route.partition("?")
    path = "/" + path.lstrip("/")
    if path == "/":
        return base
    go = quote(path, safe="/:%")
    return f"{base}?go={go}" + (f"&{query}" if query else "")


def _brand(org_name: str | None, what: str) -> str:
    who = f"StateGov on behalf of {org_name}" if org_name else "StateGov"
    return f"{who} · {what}"


def _footer_html(f: Footer) -> str:
    why = sentence(f.why)
    label = f.change_label.rstrip(".")
    change = (
        f'<a href="{e(f.change_url)}" style="{S["a2"]}">{e(label)}</a>'
        if f.change_url
        else e(label)
    )
    note = f" {e(f.change_note)}" if f.change_note else ""
    postal = get_settings().org_mail_postal_address
    leave = (
        f'<br><a href="{e(_unsub_link(f))}" style="{S["a2"]}">Unsubscribe from StateGov email</a>'
        if f.signed_unsubscribe
        else ""
    )
    return (
        f'<p style="{S["foot"]}">Why you got this: {e(why)}<br>{change}.{note}{leave}'
        + (f"<br>{e(postal)}" if postal else "")
        + "</p>"
    )


def _footer_text(f: Footer) -> list[str]:
    postal = get_settings().org_mail_postal_address
    out = ["", "--", f"Why you got this: {sentence(f.why)}"]
    label = f.change_label.rstrip(".")
    out.append(f"{label}: {f.change_url}" if f.change_url else f"{label}.")
    if f.change_note:
        out.append(f.change_note)
    if f.signed_unsubscribe:
        out.append(f"Unsubscribe from StateGov email: {_unsub_link(f)}")
    if postal:
        out.append(postal)
    return out


def _page(subject: str, brand: str | None, inner: str, f: Footer) -> str:
    head = f'<p style="{S["brand"]}">{e(brand)}</p>' if brand else ""
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width">'
        f"<title>{e(subject)}</title></head>"
        f'<body style="{S["body"]}"><div style="{S["wrap"]}">'
        f"{head}{inner}{_footer_html(f)}</div></body></html>"
    )


# ---------------------------------------------------------------------------
# Amendment alerts: right away and the daily digest
# ---------------------------------------------------------------------------


@dataclass
class AmendItem:
    id: str  # "<bill key>|<designation>", the build's own key
    bill_key: str
    bill_id: str
    des: str
    status: str
    filed: str | None
    title: str | None
    pdf: str
    desk_url: str
    triage: Tag | None = None

    @property
    def name(self) -> str:
        chamber = "Senate" if self.des.startswith("S") else "House"
        return f"{chamber} amendment {self.des[1:] if self.des[:1] in 'HS' else self.des}"


@dataclass
class AmendGroup:
    list_id: str
    list_name: str
    items: list[AmendItem] = field(default_factory=list)


def _state(it: AmendItem) -> str:
    """'Adopted, filed Feb 10'; 'Filed Feb 10' when filed is all that has happened."""
    day = _short_day(it.filed)
    st = (it.status or "").strip()
    if not st or st.lower() == "filed":
        return f"Filed {day}" if day else "Filed"
    return f"{st}, filed {day}" if day else st


def _short_day(ymd: str | None) -> str:
    if not ymd:
        return "on an unknown day"
    from datetime import date

    try:
        d = date.fromisoformat(ymd[:10])
    except ValueError:
        return ymd
    return f"{d.strftime('%b')} {d.day}"


def amendment_email(
    kind: str,
    groups: list[AmendGroup],
    *,
    to: str,
    org_name: str | None,
    day_label: str | None,
    change_url: str | None,
    change_note: str | None,
) -> Rendered:
    """kind 'now' (right away) or 'digest' (the day before's finds)."""
    ids = {it.id for g in groups for it in g.items}
    n = len(ids)
    first = groups[0].items[0]
    if kind == "digest":
        subject = f"Daily digest, {day_label}: {n} new {'amendment' if n == 1 else 'amendments'} on your watch lists"
        lede = f"Amendments StateGov found on {day_label} on bills in your watch lists."
        what = "Daily digest"
        level = "daily digest"
    else:
        subject = (
            f"New amendment on {groups[0].list_name}: {first.bill_id}, {first.name}"
            if n == 1
            else f"{n} new amendments on your watch lists"
        )
        lede = (
            "StateGov found a new amendment on a bill in your watch lists."
            if n == 1
            else f"StateGov found {n} new amendments on bills in your watch lists."
        )
        what = "Amendment alert"
        level = "right away"
    why = "; ".join(f"{g.list_name}: {level} for you" for g in groups) + "."
    f = Footer(
        to=to,
        why=why,
        change_label="Change how you hear about amendments",
        change_url=change_url,
        change_note=change_note,
    )

    def row(it: AmendItem) -> str:
        return (
            f'<div style="{S["row"]}"><a href="{e(it.desk_url)}" style="{S["no"]}">{e(it.bill_id)}</a> '
            f'<span style="{S["des"]}">{e(it.name)}</span>'
            + (f'<p style="{S["title"]}">{e(it.title)}</p>' if it.title else "")
            + _tag_html(it.triage)
            + f'<p style="{S["meta"]}">{e(_state(it))} · '
            f'<a href="{e(it.desk_url)}" style="{S["a"]}">Open in StateGov</a> · '
            f'<a href="{e(it.pdf)}" style="{S["a2"]}">Amendment PDF</a></p></div>'
        )

    inner = (
        f'<h1 style="{S["h1"]}">{e(subject)}</h1><p style="{S["lede"]}">{e(lede)}</p>'
        + "".join(
            f'<h2 style="{S["h2"]}">{e(g.list_name)}</h2>' + "".join(row(it) for it in g.items)
            for g in groups
        )
    )
    lines = [subject, "", lede, ""]
    for g in groups:
        lines.append(g.list_name.upper())
        for it in g.items:
            lines.append(f"{it.bill_id}, {sentence(it.name)} {sentence(_state(it))}")
            if it.title:
                lines.append(f"  {it.title}")
            if it.triage:
                lines.append(f"  {it.triage.line}")
            lines.append(f"  Open in StateGov: {it.desk_url}")
            lines.append(f"  Amendment PDF: {it.pdf}")
        lines.append("")
    lines += _footer_text(f)
    return Rendered(subject, _page(subject, _brand(org_name, what), inner, f), "\n".join(lines))


# ---------------------------------------------------------------------------
# Expert feedback: the request and the nudge
# ---------------------------------------------------------------------------


def _short_title(title: str | None, most: int = 140) -> str:
    """The official title, cut at a word when it runs long."""
    t = " ".join((title or "").split())
    if len(t) <= most:
        return t
    return t[: most - 3].rsplit(" ", 1)[0].rstrip(" ,;:.") + "..."


def _lines(value: str) -> str:
    """Typed text, escaped, with its line breaks kept."""
    return "<br>".join(e(x) for x in value.splitlines())


def _letter(
    subject: str, paras: list[str], link_label: str, link: str, pdf_url: str | None, f: Footer
) -> Rendered:
    """One person's message to another: paragraphs, one link, the footer. No
    heading or banner, so both parts read the same."""
    safe_pdf = _safe_https(pdf_url)
    inner = (
        "".join(f'<p style="{S["p"]}">{_lines(p)}</p>' for p in paras)
        + f'<p style="{S["p"]}"><a href="{e(link)}" style="{S["a"]}">{e(link_label)}</a></p>'
        + _official_pdf_html(safe_pdf)
    )
    links = [f"{link_label}: {link}"]
    if safe_pdf:
        links.append(f"Official PDF: {safe_pdf}")
    body = "\n\n".join([*paras, *links]) + "\n" + "\n".join(_footer_text(f))
    return Rendered(subject, _page(subject, None, inner, f), body)


def _ask_footer(to: str, sender_name: str, bill_id: str) -> Footer:
    return Footer(
        to=to,
        why=f"{sender_name} asked you about {bill_id} through StateGov.",
        change_label=f"To stop these requests, tell {sender_name}",
    )


def _no_account(expires_text: str | None) -> str:
    return "You do not need an account." + (
        f" The link works until {expires_text}." if expires_text else ""
    )


def feedback_email(
    kind: str,
    *,
    to: str,
    first_name: str | None,
    sender_name: str,
    org_name: str | None,
    bill_id: str,
    bill_title: str | None,
    question: str | None,
    note: str | None,
    due_text: str | None,
    link: str,
    expires_text: str | None,
    pdf_url: str | None = None,
) -> Rendered:
    """kind 'request' (the first message) or 'nudge' (the reminder). `pdf_url`
    is ArkLeg's official FTPDocument PDF, shown under the answer link."""
    who = f"{sender_name} at {org_name}" if org_name else sender_name
    hi = greeting(first_name)
    if kind == "nudge":
        subject = f"Reminder: how does {bill_id} affect us?"
        paras = [
            hi,
            f"A reminder from {who}: they asked how {bill_id} affects your area"
            + (f". Please answer by {sentence(due_text)}" if due_text else "."),
            "It takes about a minute. Pick one answer and add a comment if you have one.",
        ]
    else:
        subject = f"{sender_name} asked how {bill_id} affects your area"
        title = _short_title(bill_title)
        paras = [
            hi,
            f"{who} asked for your view on {bill_id}" + (f", {sentence(title)}" if title else "."),
        ]
        if question:
            paras.append(question)
        if note:
            paras.append(note)
        paras.append(_no_account(expires_text))
    f = _ask_footer(to, sender_name, bill_id)
    return _letter(subject, paras, "Open the bill and answer", link, pdf_url, f)


def _safe_https(url: str | None) -> str | None:
    return url if isinstance(url, str) and url.startswith("https://") else None


def _official_pdf_html(pdf_url: str | None) -> str:
    safe_pdf = _safe_https(pdf_url)
    if not safe_pdf:
        return ""
    return (
        f'<p style="{S["meta"]}"><a href="{e(safe_pdf)}" style="{S["a2"]}">'
        "Official PDF on arkleg.state.ar.us</a></p>"
    )


def review_invitation_email(
    *,
    to: str,
    first_name: str | None,
    sender_name: str,
    org_name: str | None,
    bill_id: str,
    bill_title: str | None,
    question: str | None,
    note: str | None,
    link: str,
    expires_text: str | None,
    pdf_url: str | None = None,
) -> Rendered:
    """A bill review request (POST /api/reviews): who asked, the bill, their
    question and note, and the reader's own link."""
    who = f"{sender_name} at {org_name}" if org_name else sender_name
    title = _short_title(bill_title)
    paras = [
        greeting(first_name),
        f"{who} asked for your comments on {bill_id}" + (f", {sentence(title)}" if title else "."),
        *[x for x in (question, note) if x and x.strip()],
        _no_account(expires_text),
    ]
    return _letter(
        f"{sender_name} asked for your comments on {bill_id}",
        paras, "Open the bill", link, pdf_url, _ask_footer(to, sender_name, bill_id),
    )


def review_comment_email(
    *, to: str, who: str, bill_id: str, where: str, comment: str, link: str, settings_url: str
) -> Rendered:
    """To the sender of a review: a comment came back. Its Reply-To is the
    reviewer, so nothing in the body is a credential."""
    f = Footer(
        to=to,
        why=f"{who} commented on a bill you sent for review.",
        change_label="Email settings",
        change_url=settings_url,
        signed_unsubscribe=False,
    )
    paras = [f"{who} commented on {bill_id}, {where}:", comment]
    return _letter(f"{who} commented on {bill_id}", paras, "Read the comments", link, None, f)


# ---------------------------------------------------------------------------
# A one-time sign-in link an organization admin sent a teammate
# ---------------------------------------------------------------------------


def signin_link_email(
    *,
    to: str,
    first_name: str | None,
    admin_name: str | None,
    org_name: str | None,
    link: str,
    minutes: int,
) -> Rendered:
    """The link signs the reader straight in, once. It is never logged or stored."""
    subject = "Your StateGov sign-in link"
    who = admin_name or "An admin of your organization"
    paras = [
        greeting(first_name),
        sentence(
            f"{who} sent you a link to sign in to StateGov"
            + (f" for {org_name}" if org_name else "")
        ),
        f"It works once and expires in {minutes} minutes.",
        SIGNIN_CODE_LINE,
        "If you did not ask for this, you can ignore it.",
    ]
    f = Footer(
        to=to,
        why=f"An admin of {org_name or 'your organization'} sent you a sign-in link.",
        change_label="Sign-in links are sent only when an admin asks",
    )
    inner = (
        f'<h1 style="{S["h1"]}">{e(subject)}</h1>'
        + "".join(f'<p style="{S["p"]}">{e(p)}</p>' for p in paras)
        + f'<p style="{S["p"]}"><a href="{e(link)}" style="{S["a"]}">Sign in to StateGov</a></p>'
    )
    body = "\n\n".join([*paras, f"Sign in to StateGov: {link}"]) + "\n" + "\n".join(_footer_text(f))
    return Rendered(subject, _page(subject, _brand(org_name, "Sign-in link"), inner, f), body)


def member_invite_email(
    *,
    to: str,
    admin_name: str | None,
    org_name: str | None,
    role_label: str,
    link: str,
) -> Rendered:
    """An admin invited this address to the organization. `link` is Clerk's
    invitation link (it carries a ticket; never logged or stored). One line
    says how sign-in works after that."""
    where = org_name or "their organization"
    who = admin_name or "An admin"
    subject = f"Join {where} on StateGov"
    paras = [
        "Hi,",
        f"{who} invited you to {where} on StateGov as {role_label}.",
        SIGNIN_CODE_LINE,
    ]
    f = Footer(
        to=to,
        why=f"An admin of {where} invited this address.",
        change_label="Invitations are sent only when an admin asks",
    )
    inner = (
        f'<h1 style="{S["h1"]}">{e(subject)}</h1>'
        + "".join(f'<p style="{S["p"]}">{e(p)}</p>' for p in paras)
        + f'<p style="{S["p"]}"><a href="{e(link)}" style="{S["a"]}">Accept the invitation</a></p>'
    )
    body = (
        "\n\n".join([*paras, f"Accept the invitation: {link}"]) + "\n" + "\n".join(_footer_text(f))
    )
    return Rendered(subject, _page(subject, _brand(org_name, "Invitation"), inner, f), body)


# ---------------------------------------------------------------------------
# The weekly report
# ---------------------------------------------------------------------------


@dataclass
class ReportBill:
    bill_id: str
    title: str | None
    url: str
    status: str | None = None
    priority: str | None = None  # top, high, watch, or None for unset
    moves: list[tuple[str, str]] = field(default_factory=list)  # (day, action text)
    amendments: list[tuple[str, str, str]] = field(default_factory=list)  # (name, status, pdf)
    # Triage tags by amendment name ("House amendment 1"), when text is on file.
    amendment_tags: dict[str, Tag] = field(default_factory=dict)
    # The bill key ("2027R:HB1001"), when known.
    key: str | None = None


def _report_lede(moved: list[ReportBill], quiet: int) -> str:
    n = len(moved)
    if n:
        return f"{n} {'bill' if n == 1 else 'bills'} moved this week." + (
            f" {quiet} more had no new action." if quiet else ""
        )
    if quiet:
        return f"No bill on this report moved this week. {quiet} bills had no new action."
    return "No bill on this report moved this week."


def _report_row_html(b: ReportBill) -> str:
    acts = "".join(
        f'<p style="{S["meta"]}">{e(_short_day(d))}: {e(t)}</p>' for d, t in b.moves[:4]
    )
    ams = "".join(
        f'<p style="{S["meta"]}">{e(nm)}, {e(st)}'
        + (f' · <a href="{e(pdf)}" style="{S["a2"]}">PDF</a>' if pdf else "")
        + "</p>"
        + _tag_html(b.amendment_tags.get(nm), "meta")
        for nm, st, pdf in b.amendments[:4]
    )
    return (
        f'<div style="{S["row"]}"><a href="{e(b.url)}" style="{S["no_plain"]}">{e(b.bill_id)}</a>'
        + (f'<p style="{S["title"]}">{e(b.title)}</p>' if b.title else "")
        + acts
        + ams
        + (f'<p style="{S["meta"]}">Now: {e(b.status)}</p>' if b.status else "")
        + (
            f'<p style="{S["meta"]}">Priority: {e(PRIORITY_LABEL[b.priority])}</p>'
            if b.priority in PRIORITY_LABEL
            else ""
        )
        + "</div>"
    )


def _report_row_text(b: ReportBill) -> list[str]:
    lines = [f"{b.bill_id}" + (f": {b.title}" if b.title else "")]
    for d, t in b.moves[:4]:
        lines.append(f"  {_short_day(d)}: {t}")
    for nm, st, pdf in b.amendments[:4]:
        lines.append(f"  {nm}, {sentence(st)}" + (f" PDF: {pdf}" if pdf else ""))
        if nm in b.amendment_tags:
            lines.append(f"    {b.amendment_tags[nm].line}")
    if b.status:
        lines.append(f"  Now: {b.status}")
    if b.priority in PRIORITY_LABEL:
        lines.append(f"  Priority: {PRIORITY_LABEL[b.priority]}")
    lines.append(f"  {b.url}")
    return lines


def _report_body(
    lede: str,
    paras: list[str],
    moved: list[ReportBill],
    report_url: str,
) -> tuple[str, list[str]]:
    """The report part every report email shares: lede, paragraphs, moved bills, the link.

    HTML (after the heading) and plain-text lines (after the subject)."""
    html = (
        f'<p style="{S["lede"]}">{e(lede)}</p>'
        + "".join(f'<p style="{S["p"]}">{e(p)}</p>' for p in paras)
        + (
            f'<h2 style="{S["h2"]}">Moved this week</h2>'
            + "".join(_report_row_html(b) for b in moved)
            if moved
            else ""
        )
        + f'<p style="{S["p"]};margin-top:20px"><a href="{e(report_url)}" style="{S["a"]}">Open the full report in StateGov</a></p>'
    )
    lines = ["", lede, ""]
    for p in paras:
        lines += [p, ""]
    if moved:
        lines.append("MOVED THIS WEEK")
        for b in moved:
            lines += _report_row_text(b)
        lines.append("")
    lines.append(f"Open the full report in StateGov: {report_url}")
    return html, lines


def weekly_report_email(
    *,
    to: str,
    org_name: str | None,
    report_name: str,
    week_label: str,
    statement: str | None,
    moved: list[ReportBill],
    quiet: int,
    report_url: str,
    owner_email: str | None,
    preview: bool = False,
) -> Rendered:
    subject = f"Weekly report on {report_name}, week ending {week_label}"
    f = Footer(
        to=to,
        why=f"{org_name or 'The sender'} added you to the recipients of this weekly report.",
        change_label=(
            f"To change who gets it, write to {owner_email}"
            if owner_email
            else "To change who gets it, ask the person who set up this report"
        ),
        change_note=None,
        preview=preview,
    )
    body, lines = _report_body(
        _report_lede(moved, quiet), [statement] if statement else [], moved, report_url
    )
    inner = f'<h1 style="{S["h1"]}">{e(subject)}</h1>' + body
    lines = [subject, *lines, *_footer_text(f)]
    return Rendered(
        subject, _page(subject, _brand(org_name, "Weekly report"), inner, f), "\n".join(lines)
    )


# ---------------------------------------------------------------------------
# A report sent now, by hand ("Send via email" on a report)
# ---------------------------------------------------------------------------


def report_send_email(
    *,
    to: str,
    first_name: str | None,
    sender_name: str,
    org_name: str | None,
    title: str,
    subject: str | None,
    note: str | None,
    week_label: str | None,
    statement: str | None,
    moved: list[ReportBill],
    quiet: int,
    report_url: str,
    expires_text: str | None,
) -> Rendered:
    subject = (subject or "").strip() or (
        f"{title}, week ending {week_label}" if week_label else title
    )
    paras = [greeting(first_name)]
    paras.append(f"{sender_name} sent you this report from StateGov.")
    if note:
        paras.append(note)
    if statement:
        paras.append(statement)
    paras.append(
        "Open the full report on the StateGov website. You do not need an account."
        + (f" The link works until {expires_text}." if expires_text else "")
    )
    f = Footer(
        to=to,
        why=f"{sender_name} sent you this report through StateGov.",
        change_label=f"To stop these, tell {sender_name}",
    )
    body, lines = _report_body(_report_lede(moved, quiet), paras, moved, report_url)
    inner = f'<h1 style="{S["h1"]}">{e(subject)}</h1>' + body
    lines = [subject, *lines, *_footer_text(f)]
    return Rendered(
        subject, _page(subject, _brand(org_name, "Report"), inner, f), "\n".join(lines)
    )


# ---------------------------------------------------------------------------
# A bill a teammate shared, and a bill added to a watch list
# ---------------------------------------------------------------------------


def _bill_notice(
    *,
    to: str,
    subject: str,
    what: str,
    org_name: str | None,
    paras: list[str],
    link: str,
    link_label: str,
    why: str,
    change_label: str,
    change_url: str | None = None,
    pdf_url: str | None = None,
    note: str | None = None,
    note_by: str | None = None,
) -> Rendered:
    f = Footer(to=to, why=why, change_label=change_label, change_url=change_url)
    safe_pdf = _safe_https(pdf_url)
    pdf_html = (
        f'<p style="{S["p"]}"><a href="{e(safe_pdf)}" style="{S["a2"]}">Official PDF on arkleg.state.ar.us</a></p>'
        if safe_pdf
        else ""
    )
    note_label = f"Note from {note_by}:" if note_by else "Note:"
    note_html = (
        f'<p style="{S["meta"]};margin:0 0 4px">{e(note_label)}</p>' + callout_html(note) if note else ""
    )
    inner = (
        f'<h1 style="{S["h1"]}">{e(subject)}</h1>'
        + "".join(f'<p style="{S["p"]}">{e(p)}</p>' for p in paras)
        + note_html
        + f'<p style="{S["p"]}"><a href="{e(link)}" style="{S["a"]}">{e(link_label)}</a></p>'
        + pdf_html
    )
    links = [f"{link_label}: {link}"]
    if safe_pdf:
        links.append(f"Official PDF: {safe_pdf}")
    noted = [f"{note_label}\n{note}"] if note else []
    body = "\n\n".join([*paras, *noted, *links]) + "\n" + "\n".join(_footer_text(f))
    return Rendered(subject, _page(subject, _brand(org_name, what), inner, f), body)


def teammate_share_email(
    *,
    to: str,
    first_name: str | None,
    sender_name: str,
    org_name: str | None,
    label: str,
    bill_title: str | None,
    note: str | None,
    link: str,
) -> Rendered:
    subject = f"{sender_name} shared {label} with you"
    paras = [
        greeting(first_name),
        f"{sender_name} shared {label}" + (f", {sentence(bill_title)}" if bill_title and bill_title.strip() else "."),
    ]
    if note:
        paras.append(note)
    return _bill_notice(
        to=to,
        subject=subject,
        what="Shared with you",
        org_name=org_name,
        paras=paras,
        link=link,
        link_label="Open it in StateGov",
        why=f"{sender_name} shared this with you through StateGov.",
        change_label=f"To stop these, tell {sender_name}",
    )


def watchlist_added_email(
    *,
    to: str,
    first_name: str | None,
    adder_name: str | None,
    org_name: str | None,
    list_name: str,
    bill_id: str,
    bill_title: str | None,
    link: str,
    pdf_url: str | None = None,
    settings_url: str | None = None,
    note: str | None = None,
) -> Rendered:
    """A person added a bill to a watch list. `adder_name` is the person who
    added it; None says the list's people added it, never a guessed name.
    `note` is the adder's reason, set apart under the bill line."""
    subject = f"New bill on {list_name}: {bill_id}"
    who = adder_name.strip() if adder_name and adder_name.strip() else "Your team"
    added = f"{who} added {bill_id} to {list_name}"
    paras = [
        greeting(first_name),
        sentence(f"{added}: {bill_title.strip()}") if bill_title and bill_title.strip() else sentence(added),
    ]
    return _bill_notice(
        to=to,
        subject=subject,
        what="Watch list",
        org_name=org_name,
        paras=paras,
        link=link,
        link_label="Open the bill in StateGov",
        why=f"You follow {list_name} for {org_name or 'your organization'}.",
        change_label="Change what you hear about this list",
        change_url=settings_url or app_url("#/settings"),
        pdf_url=pdf_url,
        note=note.strip() if note and note.strip() else None,
        note_by=adder_name.strip() if adder_name and adder_name.strip() else None,
    )


# ---------------------------------------------------------------------------
# Shared by the agenda alert and the evening digest
# ---------------------------------------------------------------------------


def when_label(t: datetime | None) -> str | None:
    """'Tue, Dec 1, 9:00 AM' in Central; the date alone when the time is midnight (not posted)."""
    if t is None:
        return None
    local = t.astimezone(CENTRAL)
    day = f"{local.strftime('%a')}, {local.strftime('%b')} {local.day}"
    if (local.hour, local.minute) == (0, 0):
        return day
    hour = local.hour % 12 or 12
    return f"{day}, {hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


# ---------------------------------------------------------------------------
# On the agenda: a watch-list bill placed on a committee agenda
# ---------------------------------------------------------------------------


@dataclass
class AgendaDocument:
    label: str
    url: str
    file_type: str | None = None


@dataclass
class AgendaItem:
    id: str  # "<bill key>@<meeting key>", one bill on one meeting's agenda
    bill_key: str
    bill_id: str
    title: str | None
    committee: str | None
    when: datetime | None
    url: str
    location: str | None = None
    position: int | None = None
    agenda_url: str | None = None
    documents: list[AgendaDocument] = field(default_factory=list)


@dataclass
class AgendaGroup:
    list_id: str
    list_name: str
    items: list[AgendaItem] = field(default_factory=list)


_AGENDA_MAX_EXHIBITS = 8


def _safe_agenda_docs(docs: list[AgendaDocument]) -> list[AgendaDocument]:
    out: list[AgendaDocument] = []
    for d in docs:
        safe = _safe_https(d.url)
        if safe:
            out.append(AgendaDocument(label=d.label or "Exhibit", url=safe, file_type=d.file_type))
    return out


def _agenda_meta(it: AgendaItem) -> list[str]:
    out = [x for x in (when_label(it.when), it.location) if x]
    if it.position:
        out.append(f"Item {it.position} on the agenda")
    return out


def agenda_email(
    groups: list[AgendaGroup],
    *,
    to: str,
    org_name: str | None,
    change_url: str | None,
    change_note: str | None,
    preview: bool = False,
) -> Rendered:
    """One email for every watch-list bill newly on a committee agenda since the last pass."""
    ids = {it.id for g in groups for it in g.items}
    n = len(ids)
    first = groups[0].items[0]
    if n == 1:
        where = f", {first.committee}" if first.committee else ""
        day = when_label(first.when)
        subject = f"On the agenda: {first.bill_id}{where}" + (f", {day}" if day else "")
    else:
        subject = f"{n} bills on your watch lists are on committee agendas"
    f = Footer(
        to=to,
        why="; ".join(f"{g.list_name}: right away for you" for g in groups) + ".",
        change_label="Change how you hear about this list",
        change_url=change_url,
        change_note=change_note,
        preview=preview,
    )

    def row(it: AgendaItem) -> str:
        meta = " · ".join(e(x) for x in _agenda_meta(it))
        agenda_href = _safe_https(it.agenda_url)
        links = f'<a href="{e(it.url)}" style="{S["a"]}">Open in StateGov</a>' + (
            f' · <a href="{e(agenda_href)}" style="{S["a2"]}">Agenda</a>' if agenda_href else ""
        )
        safe_docs = _safe_agenda_docs(it.documents)
        exhibit_html = ""
        if safe_docs:
            shown = safe_docs[:_AGENDA_MAX_EXHIBITS]
            doc_links = " · ".join(
                f'<a href="{e(d.url)}" style="{S["a2"]}">{e(d.label)}</a>' for d in shown
            )
            extra = len(safe_docs) - len(shown)
            more = f" · +{extra} more" if extra > 0 else ""
            exhibit_html = f'<p style="{S["meta"]}">Exhibits: {doc_links}{more}</p>'
        return (
            f'<div style="{S["row"]}"><a href="{e(it.url)}" style="{S["no"]}">{e(it.bill_id)}</a> '
            + (f'<span style="{S["des"]}">{e(it.committee)}</span>' if it.committee else "")
            + (f'<p style="{S["title"]}">{e(it.title)}</p>' if it.title else "")
            + f'<p style="{S["meta"]}">{meta + " · " if meta else ""}{links}</p>'
            + exhibit_html
            + "</div>"
        )

    inner = f'<h1 style="{S["h1"]}">{e(subject)}</h1>' + "".join(
        f'<h2 style="{S["h2"]}">{e(g.list_name)}</h2>' + "".join(row(it) for it in g.items)
        for g in groups
    )
    lines = [subject, ""]
    for g in groups:
        lines.append(g.list_name.upper())
        for it in g.items:
            lines.append(sentence(f"{it.bill_id}" + (f", {it.committee}" if it.committee else "")))
            if it.title:
                lines.append(f"  {it.title}")
            meta = _agenda_meta(it)
            if meta:
                lines.append("  " + ". ".join(meta) + ".")
            lines.append(f"  Open in StateGov: {it.url}")
            agenda_href = _safe_https(it.agenda_url)
            if agenda_href:
                lines.append(f"  Agenda: {agenda_href}")
            safe_docs = _safe_agenda_docs(it.documents)
            for doc in safe_docs[:_AGENDA_MAX_EXHIBITS]:
                lines.append(f"  Exhibit: {doc.label} ({doc.url})")
            if len(safe_docs) > _AGENDA_MAX_EXHIBITS:
                lines.append(
                    f"  +{len(safe_docs) - _AGENDA_MAX_EXHIBITS} more exhibits on StateGov."
                )
        lines.append("")
    lines += _footer_text(f)
    return Rendered(
        subject, _page(subject, _brand(org_name, "On the agenda"), inner, f), "\n".join(lines)
    )


# ---------------------------------------------------------------------------
# The evening digest
# ---------------------------------------------------------------------------


@dataclass
class DigestLine:
    text: str
    link: str | None = None
    link_label: str | None = None
    # An amendment line's triage tag, when its text is on file.
    triage: Tag | None = None


@dataclass
class DigestBill:
    bill_key: str
    bill_id: str
    title: str | None
    url: str
    priority: str | None = None
    lists: list[str] = field(default_factory=list)
    lines: list[DigestLine] = field(default_factory=list)


@dataclass
class DigestMatch:
    bill_key: str
    bill_id: str
    title: str | None
    url: str
    terms: list[str] = field(default_factory=list)
    lists: list[str] = field(default_factory=list)


def _priority_sections(bills: list[DigestBill]) -> list[tuple[str, list[DigestBill]]]:
    """Bills grouped top, high, watch, then unset; one plain section when none has a priority."""
    if not any(b.priority in PRIORITY_LABEL for b in bills):
        return [("Your watch lists", bills)] if bills else []
    out = []
    for p, label in (("top", "Top priority"), ("high", "High priority"), ("watch", "Watch")):
        got = [b for b in bills if b.priority == p]
        if got:
            out.append((label, got))
    rest = [b for b in bills if b.priority not in PRIORITY_LABEL]
    if rest:
        out.append(("No priority set", rest))
    return out


def evening_digest_email(
    *,
    to: str,
    org_name: str | None,
    day_label: str,
    bills: list[DigestBill],
    matches: list[DigestMatch],
    settings_url: str,
    preview: bool = False,
) -> Rendered:
    """The day's activity on a reader's watch lists, bills in priority order."""
    n, k = len(bills), len(matches)
    parts = []
    if n:
        parts.append(f"{n} {'bill' if n == 1 else 'bills'} on your watch lists moved")
    if k:
        parts.append(f"{k} new {'filing matches' if k == 1 else 'filings match'} your keywords")
    summary = ", ".join(parts) if parts else "nothing new on your watch lists"
    subject = f"Evening digest, {day_label}: {summary}"
    f = Footer(
        to=to,
        why="You turned on the evening digest in StateGov.",
        change_label="Change the digest time or turn it off",
        change_url=settings_url,
        preview=preview,
    )

    def line_html(x: DigestLine) -> str:
        link = (
            f' · <a href="{e(x.link)}" style="{S["a2"]}">{e(x.link_label or "Link")}</a>'
            if x.link
            else ""
        )
        return f'<p style="{S["meta"]}">{e(x.text)}{link}</p>' + _tag_html(x.triage, "meta")

    def bill_html(b: DigestBill) -> str:
        return (
            f'<div style="{S["row"]}"><a href="{e(b.url)}" style="{S["no_plain"]}">{e(b.bill_id)}</a>'
            + (f'<p style="{S["title"]}">{e(b.title)}</p>' if b.title else "")
            + "".join(line_html(x) for x in b.lines)
            + (f'<p style="{S["meta"]}">On {e(", ".join(b.lists))}</p>' if b.lists else "")
            + "</div>"
        )

    def match_html(m: DigestMatch) -> str:
        why = "Matched " + ", ".join(m.terms) if m.terms else "Matched your keywords"
        on = f" for {', '.join(m.lists)}" if m.lists else ""
        return (
            f'<div style="{S["row"]}"><a href="{e(m.url)}" style="{S["no_plain"]}">{e(m.bill_id)}</a>'
            + (f'<p style="{S["title"]}">{e(m.title)}</p>' if m.title else "")
            + f'<p style="{S["meta"]}">{e(why + on)}</p></div>'
        )

    sections = _priority_sections(bills)
    inner = (
        f'<h1 style="{S["h1"]}">{e(subject)}</h1>'
        + "".join(
            f'<h2 style="{S["h2"]}">{e(label)}</h2>' + "".join(bill_html(b) for b in got)
            for label, got in sections
        )
        + (
            f'<h2 style="{S["h2"]}">New filings that match your keywords</h2>'
            + "".join(match_html(m) for m in matches)
            if matches
            else ""
        )
    )
    lines = [subject, ""]
    for label, got in sections:
        lines.append(label.upper())
        for b in got:
            lines.append(f"{b.bill_id}" + (f": {b.title}" if b.title else ""))
            for x in b.lines:
                lines.append(f"  {x.text}")
                if x.link:
                    lines.append(f"    {x.link_label or 'Link'}: {x.link}")
                if x.triage:
                    lines.append(f"    {x.triage.line}")
            if b.lists:
                lines.append(f"  On {', '.join(b.lists)}")
            lines.append(f"  {b.url}")
        lines.append("")
    if matches:
        lines.append("NEW FILINGS THAT MATCH YOUR KEYWORDS")
        for m in matches:
            lines.append(f"{m.bill_id}" + (f": {m.title}" if m.title else ""))
            if m.terms:
                lines.append(
                    f"  Matched {', '.join(m.terms)}"
                    + (f" for {', '.join(m.lists)}" if m.lists else "")
                )
            lines.append(f"  {m.url}")
        lines.append("")
    lines += _footer_text(f)
    return Rendered(
        subject, _page(subject, _brand(org_name, "Evening digest"), inner, f), "\n".join(lines)
    )
