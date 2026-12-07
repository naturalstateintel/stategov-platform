"""Onboarding email templates: one plain-text and one HTML file per email.

Templates live in `templates/<email_key>.txt` and `templates/<email_key>.html`
and use `string.Template` variables ($first_name, $invite_url, ...). The text
file's first line is `Subject: ...`. A line starting with `[team]` is kept only
for organization types that invite a team (every type but legislator_office),
with the marker removed.

No customer names or addresses live here; everything specific to an
organization arrives as a variable.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from pathlib import Path
from string import Template

TEMPLATES = Path(__file__).resolve().parent / "templates"

# Organization types that get the "invite your team" step and email.
TEAM_TYPES = frozenset({"lobbying_firm", "in_house", "association"})

_TEAM_MARK = "[team]"


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str


def _keep_lines(body: str, org_type: str) -> str:
    keep_team = org_type in TEAM_TYPES
    out = []
    for line in body.splitlines():
        if line.startswith(_TEAM_MARK):
            if not keep_team:
                continue
            line = line[len(_TEAM_MARK) :]
        out.append(line)
    return "\n".join(out) + "\n"


def render(email_key: str, org_type: str, variables: dict[str, str]) -> RenderedEmail:
    """Render one email. A missing variable raises KeyError rather than
    sending a literal `$name` to a customer."""
    raw_text = (TEMPLATES / f"{email_key}.txt").read_text()
    raw_html = (TEMPLATES / f"{email_key}.html").read_text()
    first, _, body = raw_text.partition("\n")
    if not first.startswith("Subject: "):
        raise ValueError(f"{email_key}.txt must start with a Subject: line")
    subject = Template(first[len("Subject: ") :]).substitute(variables).strip()
    text = Template(_keep_lines(body.lstrip("\n"), org_type)).substitute(variables)
    escaped = {k: html.escape(v, quote=True) for k, v in variables.items()}
    html_body = Template(_keep_lines(raw_html, org_type)).substitute(escaped)
    return RenderedEmail(subject=subject, text=text, html=html_body)


def first_name(full_name: str | None) -> str:
    name = (full_name or "").strip()
    return name.split()[0] if name else "there"


def welcome(
    *, org_type: str, contact_name: str | None, invite_url: str, booking_url: str
) -> RenderedEmail:
    return render(
        "welcome",
        org_type,
        {
            "first_name": first_name(contact_name),
            "invite_url": invite_url,
            "booking_url": booking_url,
        },
    )
