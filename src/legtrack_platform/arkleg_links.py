"""ArkLeg document links, built once for the API and the alert emails."""

from __future__ import annotations

from urllib.parse import quote

ARKLEG_BASE = "https://www.arkleg.state.ar.us"


def amendment_designation(chamber: str | None, amendment_number: str | None) -> str | None:
    """ArkLeg's name for an amendment: amending chamber letter plus number.

    ArkLeg numbers amendments per chamber, so one bill can carry both a House
    Amendment 1 and a Senate Amendment 1 ("H1" and "S1"). The number alone is
    not an identity.
    """
    letter = (chamber or "").strip().upper()[:1]
    number = (amendment_number or "").strip()
    if letter not in ("H", "S") or not number:
        return None
    return f"{letter}{number}"


def amendment_pdf_url(
    bill_id: str | None,
    session_code: str | None,
    chamber: str | None,
    amendment_number: str | None,
) -> str | None:
    """The ArkLeg PDF for one amendment, e.g. `/AMEND/2025R/Public/SB615-S1.pdf`.

    ArkLeg serves a 42-byte GIF with status 200 for a path that does not exist,
    so a wrong name looks like a working link. The old `{bill}-{n}.pdf` form was
    exactly that. Returns None when the chamber is unknown rather than guess.
    """
    designation = amendment_designation(chamber, amendment_number)
    if not bill_id or not session_code or designation is None:
        return None
    path = f"/AMEND/{session_code}/Public/{bill_id}-{designation}.pdf"
    return f"{ARKLEG_BASE}/Home/FTPDocument?path={quote(path, safe='')}"
