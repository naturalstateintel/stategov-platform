"""The amendment triage tag in organization mail.

Each amendment in an amendment alert, the evening digest or a weekly report
carries the fast triage signal (amendment_triage.classify_amendment_text) when
its extracted text is on file: "[Substantive]", "[Technical]" or "[Cosmetic]"
and a short plain-English reason.

The texts for one mail build are read in one query (none when it has no
amendments). The tag is best effort: missing or blank text, a failed read, or
a failed classification leaves the amendment untagged. It never invents a
level and never holds up or drops an email.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..amendment_triage import classify_amendment_text

logger = logging.getLogger(__name__)

# "Substantive: ...", "Technical: ...", "Cosmetic only: ..." The tag already names the level.
_LEVEL_PREFIX = re.compile(r"^\s*(?:substantive|technical|cosmetic)(?:\s+only)?\s*:\s*", re.I)


@dataclass(frozen=True)
class Tag:
    level: str  # substantive, technical, cosmetic
    label: str  # Substantive, Technical, Cosmetic
    summary: str

    @property
    def marker(self) -> str:
        return f"[{self.label}]"

    @property
    def line(self) -> str:
        return f"{self.marker} {self.summary}" if self.summary else self.marker


def plain(s: str) -> str:
    """Em and en dashes as plain punctuation."""
    s = re.sub(r"\s*\u2014\s*", ", ", s)  # em dash
    s = re.sub(r"(?<=\d)\s*\u2013\s*(?=\d)", "-", s)  # en dash in a range
    s = re.sub(r"\s*\u2013\s*", ", ", s)
    return re.sub(r",\s*([,.;:])", r"\1", s).strip()


def tag_for(amendment_text: str | None) -> Tag | None:
    """The tag for one amendment's text, or None when there is nothing safe to say."""
    if not isinstance(amendment_text, str) or not amendment_text.strip():
        return None
    try:
        t = classify_amendment_text(amendment_text)
    except Exception:
        logger.warning("org mail: amendment triage failed; sending untagged", exc_info=True)
        return None
    if t is None or t.level not in ("substantive", "technical", "cosmetic"):
        return None
    summary = plain(_LEVEL_PREFIX.sub("", t.summary_line or ""))
    if summary:
        summary = summary[:1].upper() + summary[1:]
    return Tag(t.level, plain(t.label), summary)


def designation(chamber: object, number: object) -> str | None:
    """'H1' from ('House' or 'H', '1'); None without a number."""
    num = str(number or "").strip()
    return (str(chamber or "").strip().upper()[:1] or "H") + num if num else None


async def amendment_tags(
    db: AsyncSession, wanted: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], Tag]:
    """{(bill key, designation): Tag} for the amendments asked about that have text on file.

    `wanted` holds (bill key "2027R:HB1001", designation "H1") pairs. One
    query for all of them, none when there are none. A failed read is logged
    and gives no tags; a savepoint keeps it from aborting the pass.
    """
    want = {(k, d) for k, d in wanted if k and d}
    if not want:
        return {}
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    text(
                        """
                        SELECT ses.code || ':' || b.bill_id AS key, a.chamber,
                               a.amendment_number, t.text_content
                        FROM amendments a
                        JOIN bills b ON b.id = a.bill_id
                        JOIN sessions ses ON ses.id = b.session_id
                        JOIN amendment_texts t ON t.amendment_id = a.id
                        WHERE (ses.code || ':' || b.bill_id) = ANY(:keys)
                          AND t.extract_status = 'ok'
                        """
                    ),
                    {"keys": sorted({k for k, _d in want})},
                )
            ).all()
    except Exception:
        logger.warning("org mail: could not read amendment texts; sending untagged", exc_info=True)
        return {}
    out: dict[tuple[str, str], Tag] = {}
    for key, chamber, number, body in rows:
        pair = (key, designation(chamber, number) or "")
        if pair in want and pair not in out:
            tag = tag_for(body)
            if tag is not None:
                out[pair] = tag
    return out
