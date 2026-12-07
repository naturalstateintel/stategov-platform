"""Client capabilities for /api/docket/* (contract: docs/docket-contract.md).

App builds already on phones were written against a closed set of levels and
coverage states. A response for a client that does not send the capability
header must stay exactly what it is today. New levels, coverage states and
fields are served only to a client that names the capability for them.

``photos-v1`` is the first capability served (/reps, /bodies/{id},
/members/{id}). This module is the one place the header is read, so every
route answers the same way, and the golden test imports the legacy enum sets
from here.
"""

from __future__ import annotations

from collections.abc import Mapping

CAPABILITY_HEADER = "X-Square-Capabilities"

# Reserved capability names. A capability is listed here when its contract
# section in docs/docket-contract.md is written, and served once its
# workstream lands. Unknown names in the header are ignored.
LEVELS_V2 = "levels-v2"  # open Level set (town, school_district, water_system, ...)
COVERAGE_V2 = "coverage-v2"  # the seven coverage states plus "none here" (plan 3.4)
GOVERNMENTS_V1 = "governments-v1"  # PlaceResponse.governments[] from the geography spine
RESOLVED_V1 = "resolved-v1"  # PlaceResponse.resolved: exact | zip_only | near
PHOTOS_V1 = "photos-v1"  # Member.photo: {url, source_id} | null (served)
KNOWN_CAPABILITIES = frozenset({LEVELS_V2, COVERAGE_V2, GOVERNMENTS_V1, RESOLVED_V1, PHOTOS_V1})

# What a client without capabilities knows. Contract section 2 (enums) of
# specs/plans/docket-build-contract.md, as of 2026-10-26.
LEGACY_LEVELS = frozenset({"city", "county", "schools", "state"})
LEGACY_COVERAGE_STATUS = frozenset({"live", "limited", "blocked"})
LEGACY_BODY_KINDS = frozenset(
    {
        "city_council",
        "planning_commission",
        "utility_board",
        "quorum_court",
        "school_board",
        "state_house",
        "state_senate",
    }
)
LEGACY_OUTCOME_STATUS = frozenset(
    {
        "scheduled",
        "not_posted",
        "passed",
        "failed",
        "tabled",
        "postponed",
        "withdrawn",
        "continued",
        "no_vote",
        "see_source",
    }
)
LEGACY_VOTE_KIND = frozenset({"named", "tally", "unanimous", "voice"})
LEGACY_OUTCOME_SOURCE_KIND = frozenset({"minutes", "agenda", "official_record", "video"})
LEGACY_SOURCE_KIND = frozenset(
    {"agenda", "agenda_packet", "minutes", "video", "roster", "boundary", "official_record"}
)
# "docx" is served today (Word agendas) although the build contract and the
# app's wire.ts type list only the first three; the app does not read the
# field, so it stays legal for old clients.
LEGACY_TEXT_METHOD = frozenset({"pdf_text", "ocr", "html", "docx"})
LEGACY_PLAIN_METHOD = frozenset({"ai_from_source", "derived", "as_posted"})
LEGACY_MEETING_STATUS = frozenset({"scheduled", "held", "cancelled"})
LEGACY_ITEM_KIND = frozenset({"action", "public_hearing", "info", "procedural"})
LEGACY_POSITION = frozenset(
    {"yes", "no", "abstain", "present", "absent", "recused", "not_voting", "excused"}
)
LEGACY_BOUNDARY_LAYERS = frozenset(
    {
        "zcta",
        "city",
        "county",
        "school_district",
        "state_house",
        "state_senate",
        "city_ward",
        "jp_district",
        "school_zone",
    }
)

# (path pattern, allowed values) for responses to a client without
# capabilities. Paths are normalized: list elements are "[]", nested keys
# joined with "." ("bodies[].coverage.status"). fnmatch patterns.
LEGACY_ENUMS: list[tuple[str, frozenset[str]]] = [
    ("level", LEGACY_LEVELS),
    ("*.level", LEGACY_LEVELS),
    ("*coverage.status", LEGACY_COVERAGE_STATUS),
    ("bodies[].kind", LEGACY_BODY_KINDS),
    ("*body.kind", LEGACY_BODY_KINDS),
    ("*outcome.status", LEGACY_OUTCOME_STATUS),
    ("*outcome.vote_kind", LEGACY_VOTE_KIND),
    ("*outcome.source_kind", LEGACY_OUTCOME_SOURCE_KIND),
    ("sources[].kind", LEGACY_SOURCE_KIND),
    ("sources[].text_method", LEGACY_TEXT_METHOD),
    ("*plain_method", LEGACY_PLAIN_METHOD),
    ("plain.method", LEGACY_PLAIN_METHOD),
    ("status", LEGACY_MEETING_STATUS),
    ("upcoming[].status", LEGACY_MEETING_STATUS),
    ("recent[].status", LEGACY_MEETING_STATUS),
    ("next[].status", LEGACY_MEETING_STATUS),
    ("meeting.status", LEGACY_MEETING_STATUS),
    ("*items[].kind", LEGACY_ITEM_KIND),
    ("*position", LEGACY_POSITION),
    ("features[].properties.layer", LEGACY_BOUNDARY_LAYERS),
]


def client_capabilities(headers: Mapping[str, str]) -> frozenset[str]:
    """The known capabilities a request names, from ``X-Square-Capabilities``.

    The header is a comma- or space-separated list, case-insensitive. Unknown
    names are dropped, so an old server ignores a newer client's flags and the
    answer falls back to the legacy shape.
    """
    raw = headers.get(CAPABILITY_HEADER) or headers.get(CAPABILITY_HEADER.lower()) or ""
    names = {t.strip().lower() for t in raw.replace(",", " ").split()}
    return frozenset(names & KNOWN_CAPABILITIES)


# A level the spine knows, as a client without levels-v2 sees it. None means
# the government is left out of that client's answer (it has no legacy level).
# Planned, not applied anywhere yet (WS3 and WS12 apply it).
LEGACY_LEVEL_FOR: dict[str, str | None] = {
    "city": "city",
    "town": "city",  # Arkansas towns are municipalities; old builds show them as a city
    "county": "county",
    "school_district": "schools",
    "schools": "schools",
    "charter": None,
    "water_system": None,
    "special_district": None,
    "state": "state",
}


def legacy_level(level: str) -> str | None:
    return LEGACY_LEVEL_FOR.get(level)
