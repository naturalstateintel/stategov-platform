"""What The Docket covers: the zips, their governments, bodies and map layers.

This is configuration, not data. It names the bodies and where their public
records live. Every fact (members, meetings, votes, shapes) is read from those
sources by the collectors and stored with a source link.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class PlaceDef:
    zip: str
    name: str
    county: str


# Covered zips. Contract section 1: other zips return 404 zip_not_covered.
PLACES: list[PlaceDef] = [
    PlaceDef("72801", "Russellville", "Pope County"),
    PlaceDef("71901", "Hot Springs", "Garland County"),
    PlaceDef("71913", "Hot Springs", "Garland County"),
    PlaceDef("72315", "Blytheville", "Mississippi County"),
    PlaceDef("72370", "Osceola", "Mississippi County"),
    PlaceDef("72201", "Little Rock", "Pulaski County"),
    PlaceDef("72202", "Little Rock", "Pulaski County"),
    PlaceDef("72204", "Little Rock", "Pulaski County"),
    PlaceDef("72205", "Little Rock", "Pulaski County"),
    PlaceDef("72207", "Little Rock", "Pulaski County"),
    PlaceDef("72209", "Little Rock", "Pulaski County"),
    PlaceDef("72211", "Little Rock", "Pulaski County"),
    PlaceDef("72212", "Little Rock", "Pulaski County"),
    PlaceDef("72227", "Little Rock", "Pulaski County"),
]
COVERED_ZIPS: dict[str, str] = {p.zip: p.name for p in PLACES}
# A government counts for a zip when at least this share of the zip is inside
# it. Below this the overlap is an edge sliver from simplified outlines.
MIN_SHARE = 0.01

CITY_PUBLISHER = "City of Russellville"
COUNTY_PUBLISHER = "Pope County"
SCHOOLS_PUBLISHER = "Russellville School District"
CITYCORP_PUBLISHER = "City Corporation"
HOT_SPRINGS_PUBLISHER = "City of Hot Springs"
GARLAND_PUBLISHER = "Garland County"

# Bodies whose members are appointed, not elected, with where that is published.
# Appendix D of the City Council Rules of Procedure ("Table of Boards and
# Commissions") gives "Appointed by" and "Confirmed by" for each. Every other
# body in the registry is elected.
_COUNCIL_RULES = (
    "https://www.russellvillearkansas.org/DocumentCenter/View/12511/"
    "City-Council-Rules-of-Procedure-15th-Edition-1-13-2026"
)
APPOINTED: dict[str, dict[str, str]] = {
    "russellville-planning-commission": {
        "how": "Appointed by the Mayor, confirmed by the City Council",
        "source_url": _COUNCIL_RULES,
    },
    "russellville-city-corporation": {
        "how": "Appointed by the City Corporation Board, confirmed by the City Council",
        "source_url": _COUNCIL_RULES,
    },
    # Board packet of October 6, 2026, Resolution R-26-178 ("A Resolution
    # Appointing Brock Baker And Janice Davis To The Hot Springs Planning Commission").
    "hot-springs-planning-commission": {
        "how": "Appointed by the Board of Directors",
        "source_url": "https://www.hotspringsar.gov/AgendaCenter/ViewFile/Agenda/_10062026-1308",
    },
}
STATE_PUBLISHER = "Arkansas General Assembly"
CENSUS_PUBLISHER = "U.S. Census Bureau"
AR_GIS_PUBLISHER = "Arkansas GIS Office"


@dataclass(frozen=True)
class JurisdictionDef:
    slug: str
    level: str
    name: str
    geoid: str | None
    boundary_layer: str | None  # layer whose feature is this jurisdiction's outline


JURISDICTIONS: list[JurisdictionDef] = [
    JurisdictionDef("city-of-russellville", "city", "City of Russellville", "0561670", "city"),
    JurisdictionDef("pope-county", "county", "Pope County", "05115", "county"),
    JurisdictionDef(
        "russellville-school-district",
        "schools",
        "Russellville School District",
        "0512060",
        "school_district",
    ),
    # Garland County
    JurisdictionDef("city-of-hot-springs", "city", "City of Hot Springs", "0533400", "city"),
    JurisdictionDef("garland-county", "county", "Garland County", "05051", "county"),
    *(
        JurisdictionDef(slug, "schools", name, geoid, "school_district")
        for slug, name, geoid in (
            ("hot-springs-school-district", "Hot Springs School District", "0507890"),
            ("lakeside-school-district", "Lakeside School District", "0508670"),
            ("lake-hamilton-school-district", "Lake Hamilton School District", "0508610"),
            ("fountain-lake-school-district", "Fountain Lake School District", "0506420"),
            (
                "cutter-morning-star-school-district",
                "Cutter-Morning Star School District",
                "0504860",
            ),
            ("jessieville-school-district", "Jessieville School District", "0507920"),
            ("mountain-pine-school-district", "Mountain Pine School District", "0510170"),
        )
    ),
    # Mississippi County
    JurisdictionDef("city-of-blytheville", "city", "City of Blytheville", "0507330", "city"),
    JurisdictionDef("city-of-osceola", "city", "City of Osceola", "0552580", "city"),
    JurisdictionDef("mississippi-county", "county", "Mississippi County", "05093", "county"),
    *(
        JurisdictionDef(slug, "schools", name, geoid, "school_district")
        for slug, name, geoid in (
            ("blytheville-school-district", "Blytheville School District", "0503320"),
            ("osceola-school-district", "Osceola School District", "0510950"),
            ("gosnell-school-district", "Gosnell School District", "0500029"),
            ("armorel-school-district", "Armorel School District", "0502550"),
            ("rivercrest-school-district", "Rivercrest School District", "0500045"),
            ("manila-school-district", "Manila School District", "0500046"),
        )
    ),
    # Little Rock
    JurisdictionDef("city-of-little-rock", "city", "City of Little Rock", "0541000", "city"),
    JurisdictionDef("pulaski-county", "county", "Pulaski County", "05119", "county"),
    JurisdictionDef(
        "little-rock-school-district",
        "schools",
        "Little Rock School District",
        "0509000",
        "school_district",
    ),
    JurisdictionDef(
        "pulaski-county-special-school-district",
        "schools",
        "Pulaski County Special School District",
        "0511850",
        "school_district",
    ),
    JurisdictionDef("state-of-arkansas", "state", "State of Arkansas", "05", None),
]


@dataclass(frozen=True)
class BodyDef:
    slug: str
    jurisdiction: str
    level: str
    kind: str
    name: str
    short_name: str
    website_url: str | None
    video_channel_url: str | None
    seat_layer: str | None
    coverage: dict = field(default_factory=dict)


def _not_yet(note: str | None) -> dict:
    return {
        "agendas": False,
        "minutes": False,
        "named_votes": False,
        "video": False,
        "note": note or "Not collected yet.",
    }


CITY_YT = "UCQsZOTYIZuOo_43fKcYZWKQ"
POPE_YT = "UCUUPiHc3lxKSi_bIIhpgcvA"
HOT_SPRINGS_YT = "UCvSlS0dSXw_50XhzT9E_kMA"

BODIES: list[BodyDef] = [
    BodyDef(
        "russellville-city-council",
        "city-of-russellville",
        "city",
        "city_council",
        "Russellville City Council",
        "City Council",
        "https://www.russellvillearkansas.org/307/City-Council",
        f"https://www.youtube.com/channel/{CITY_YT}",
        "city_ward",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": True,
            "note": "Minutes list each member's vote on ordinances. Other votes are published as counts.",
            "votes_note": "Minutes list each member's vote on ordinances only. Other votes are counts.",
        },
    ),
    BodyDef(
        "russellville-planning-commission",
        "city-of-russellville",
        "city",
        "planning_commission",
        "Russellville Planning Commission",
        "Planning Commission",
        "https://www.russellvillear.gov/AgendaCenter",
        f"https://www.youtube.com/channel/{CITY_YT}",
        None,
        {"agendas": True, "minutes": True, "named_votes": False, "video": True, "note": None},
    ),
    BodyDef(
        "russellville-city-corporation",
        "city-of-russellville",
        "city",
        "utility_board",
        "City Corporation Board of Directors",
        "City Corporation",
        "https://www.citycorporation.com/administration/",
        None,
        None,
        {
            "agendas": True,
            "minutes": True,
            "named_votes": False,
            "video": False,
            "note": "City Corporation runs Russellville's water and sewer system. Outcomes come "
            "from the draft minutes printed in the next month's board packet, before the board "
            "approves them. The minutes name who made and seconded each motion and say it passed "
            "unanimously; they do not list each director's vote. A few packets have no minutes, "
            "so some past meetings show no outcome.",
            "votes_note": "The minutes name who made and seconded each motion and say it passed "
            "unanimously. They do not list each director's vote.",
        },
    ),
    BodyDef(
        "pope-quorum-court",
        "pope-county",
        "county",
        "quorum_court",
        "Pope County Quorum Court",
        "Quorum Court",
        "https://www.popecountyar.gov/justices-of-peace",
        f"https://www.youtube.com/channel/{POPE_YT}",
        "jp_district",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": True,
            "note": "Outcomes and votes come from the Journals of Proceedings provided by the "
            "Pope County Clerk. A journal arrives after the court approves it, usually at the "
            "next month's meeting. The meeting video is linked when it is posted.",
            "votes_note": "Each justice's vote on ordinances and resolutions comes from the Journals "
            "of Proceedings provided by the Pope County Clerk. Other votes are by voice.",
        },
    ),
    BodyDef(
        "rsd-school-board",
        "russellville-school-district",
        "schools",
        "school_board",
        "Russellville School District Board of Education",
        "School Board",
        "https://meetings.boardbook.org/Public/Organization/2994",
        None,
        "school_zone",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": False,
            "note": "Board members' zones are not published with the roster yet.",
        },
    ),
    # Garland County (docket/garland.py)
    BodyDef(
        "hot-springs-board",
        "city-of-hot-springs",
        "city",
        "city_council",
        "Hot Springs Board of Directors",
        "Board of Directors",
        "https://www.hotspringsar.gov/223/Board-of-Directors",
        f"https://www.youtube.com/channel/{HOT_SPRINGS_YT}",
        "city_ward",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": True,
            "note": (
                "Agendas and draft minutes come from the board packet the city posts before each"
                " meeting, so a meeting's outcomes appear when the next packet is posted. 2025"
                " outcomes come from the scanned approved minutes."
            ),
            "votes_note": (
                "Minutes list each director's vote on items decided by roll call. Consent agenda"
                " items pass together by voice vote and are shown as counts."
            ),
        },
    ),
    BodyDef(
        "hot-springs-planning-commission",
        "city-of-hot-springs",
        "city",
        "planning_commission",
        "Hot Springs Planning Commission",
        "Planning Commission",
        "https://www.hotspringsar.gov/AgendaCenter",
        None,
        None,
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": False,
            "note": (
                "Minutes, and agendas since 2026, are scanned and read with OCR, so a name can"
                " carry a reading error. Commissioners are not listed as members yet."
            ),
            "votes_note": "Minutes list each commissioner's vote on each case.",
        },
    ),
    BodyDef(
        "garland-quorum-court",
        "garland-county",
        "county",
        "quorum_court",
        "Garland County Quorum Court",
        "Quorum Court",
        "https://www.garlandcounty.org/AgendaCenter",
        None,
        "jp_district",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": False,
            "note": (
                "Agendas and draft minutes come from the packet the county posts before each"
                " meeting, so a meeting's outcomes appear when the next packet is posted."
            ),
            "votes_note": (
                "Minutes list each justice's vote on resolutions and ordinances decided by roll"
                " call. Items passed by voice vote are shown without names."
            ),
        },
    ),
    BodyDef(
        "hssd-school-board",
        "hot-springs-school-district",
        "schools",
        "school_board",
        "Hot Springs School District Board of Education",
        "Hot Springs School Board",
        "https://hssd.community.diligentoneplatform.com",
        None,
        None,
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": False,
            "note": "Agendas and minutes come from the district's Diligent Community portal, "
            "from 2025 on. Minutes are posted after the board approves them at the next regular "
            "meeting. Work sessions and special called meetings post an agenda but no minutes, "
            "so they show no outcomes. The board list is taken from the latest minutes, because "
            "the portal's member page is out of date.",
            "votes_note": "The minutes name who moved and seconded each motion and list each "
            "member's vote (Aye or absent). A member who recused is counted as abstaining.",
        },
    ),
    BodyDef(
        "lrsd-school-board",
        "little-rock-school-district",
        "schools",
        "school_board",
        "Little Rock School District Board of Directors",
        "Little Rock School Board",
        "https://lrsd.community.diligentoneplatform.com",
        None,
        "school_zone",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": False,
            "note": "Agendas and minutes come from the district's Diligent Community portal, "
            "from 2025 on. Minutes are posted after the board approves them. Closed personnel "
            "hearings are left out. Zones come from the board's member page; some members are "
            "listed without one, and one is listed as Zone 8, which is not on the state's "
            "7-zone map. A few 2025 minutes are only a PDF, and some say a motion carried "
            "without the count.",
            "votes_note": "The minutes name who moved and seconded each motion and list each "
            "member's vote (for, against, absent). A member who recused is counted as abstaining.",
        },
    ),
    # Mississippi County
    BodyDef(
        "blytheville-city-council",
        "city-of-blytheville",
        "city",
        "city_council",
        "Blytheville City Council",
        "City Council",
        "https://cityofblytheville.gov/government/city-council",
        None,
        "city_ward",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": False,
            "video": False,
            "note": "Agendas and minutes come from the city's Agendas & Minutes page, from 2025 "
            "on. A meeting's outcomes appear once its minutes are posted. The minutes give each "
            "vote as a count and name who made and seconded the motion.",
            "votes_note": "The minutes give each vote as a count (for example 6/0) and name who "
            "made and seconded the motion. They name a member only when that member voted no "
            "or abstained, so votes are counts, not each member's position.",
        },
    ),
    BodyDef(
        "osceola-city-council",
        "city-of-osceola",
        "city",
        "city_council",
        "Osceola City Council",
        "City Council",
        "https://osceolaar.org/2026-public-documents",
        None,
        "city_ward",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": False,
            "video": False,
            "note": "Agendas and outcomes come from the monthly council packets on the city's "
            "website, from 2025 on. Outcomes come from the draft minutes printed in the next "
            "month's packet, before the council approves them, so the latest meeting has none "
            "yet. Some packets are scans, read by text recognition, and a few minutes are cut "
            "short in the packet. Council members and their wards are not listed yet.",
            "votes_note": "The minutes name who made and seconded each motion and say all members "
            "were in favor, or name who voted no. They give no count, so votes are not "
            "each member's position.",
        },
    ),
    # School boards on Apptegy (Thrillshare) district sites.
    BodyDef(
        "armorel-school-board",
        "armorel-school-district",
        "schools",
        "school_board",
        "Armorel School District Board of Education",
        "Armorel School Board",
        "https://armorelar.sites.thrillshare.com/page/board-of-education",
        None,
        "school_zone",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": False,
            "note": "Agendas and minutes come from the district's website, from 2025 on. "
            "Board members' zones come from the district's board page.",
        },
    ),
    BodyDef(
        "gosnell-school-board",
        "gosnell-school-district",
        "schools",
        "school_board",
        "Gosnell School District Board of Education",
        "Gosnell School Board",
        "https://gosnellar.sites.thrillshare.com/page/school-board",
        None,
        "school_zone",
        {
            "agendas": False,
            "minutes": True,
            "named_votes": False,
            "video": False,
            "note": "Minutes come from the district's website, from 2025 on. Agendas are "
            "posted as scans and are not read yet. Board members' zones are not published "
            "with the roster.",
            "votes_note": "The minutes name who made and seconded each motion and record "
            "that all members voted in favor; they do not list each member's vote.",
        },
    ),
    BodyDef(
        "osceola-school-board",
        "osceola-school-district",
        "schools",
        "school_board",
        "Osceola School District Board of Education",
        "Osceola School Board",
        "https://osceolasdar.sites.thrillshare.com/page/school-board",
        None,
        "school_zone",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": False,
            "video": False,
            "note": "Agendas and minutes are scans posted on the district's website, read "
            "with text recognition, from 2025 on. Board members' zones are not published "
            "with the roster.",
            "votes_note": 'The minutes give vote counts ("Motion passed 5-0"), not each '
            "member's vote.",
        },
    ),
    BodyDef(
        "manila-school-board",
        "manila-school-district",
        "schools",
        "school_board",
        "Manila School District Board of Education",
        "Manila School Board",
        "https://manilaar.sites.thrillshare.com/page/school-board",
        None,
        None,
        {
            "agendas": True,
            "minutes": True,
            "named_votes": False,
            "video": False,
            "note": "Agendas and minutes are scans posted on the district's website, read "
            "with text recognition, from 2025 on. Agendas are posted only from July 2026 "
            "on. The district's website has no board roster.",
            "votes_note": 'The minutes give vote counts ("Motion passed 7/0"), not each '
            "member's vote.",
        },
    ),
    BodyDef(
        "lake-hamilton-school-board",
        "lake-hamilton-school-district",
        "schools",
        "school_board",
        "Lake Hamilton School District Board of Education",
        "Lake Hamilton School Board",
        "https://lakehamiltonschooldistrictar.sites.thrillshare.com/page/school-board",
        None,
        None,
        {
            "agendas": True,
            "minutes": True,
            "named_votes": False,
            "video": False,
            "note": "Minutes come from the district's website, from 2025 on; the 2026 "
            "minutes are scans, read with text recognition. The district keeps only the "
            "next meeting's agenda "
            "online, so earlier meetings come from their minutes alone. The district's "
            "website has no board roster.",
            "votes_note": 'The minutes give vote counts ("motion passed 5-0"), not each '
            "member's vote.",
        },
    ),
    BodyDef(
        "little-rock-board",
        "city-of-little-rock",
        "city",
        "city_council",
        "Little Rock Board of Directors",
        "Board of Directors",
        "https://littlerock.gov/government/board-of-directors/meeting-agendas/",
        None,
        "city_ward",
        {
            "agendas": True,
            "minutes": False,
            "named_votes": False,
            "video": False,
            "note": "Agendas come from the city's website from 2025 on. The city keeps its "
            "minutes in an online archive whose newest public minutes are from March 2024, so "
            "outcomes and votes are not shown yet.",
            "votes_note": "The city has not published minutes since March 2024, so directors' "
            "votes are not available.",
        },
    ),
    BodyDef(
        "pulaski-quorum-court",
        "pulaski-county",
        "county",
        "quorum_court",
        "Pulaski County Quorum Court",
        "Quorum Court",
        "https://www.pulaskicounty.net/quorum-court",
        None,
        "jp_district",
        {
            "agendas": True,
            "minutes": True,
            "named_votes": True,
            "video": True,
            "note": "Agendas and minutes come from the county's public document archive from "
            "2025 on. Both are scanned pages read by text recognition, so a word can be misread. "
            "The county often posts an agenda after the meeting and minutes one to two months "
            "later. Committee meetings are not included. The meeting video is linked when the "
            "minutes give it.",
            "votes_note": "Each justice's vote on ordinances and resolutions comes from the court's "
            "minutes. A justice who voted Present is shown as abstaining. Voice votes do not "
            "name anyone.",
        },
    ),
    # Bodies below start with no coverage. A collector sets the real coverage
    # when it is built; until then the API lists them as not in The Docket yet.
    *(
        BodyDef(slug, jur, level, kind, name, short, url, None, seat, _not_yet(note))
        for slug, jur, level, kind, name, short, url, seat, note in (
            # Garland County
            (
                "lakeside-school-board",
                "lakeside-school-district",
                "schools",
                "school_board",
                "Lakeside School District Board of Education",
                "Lakeside School Board",
                None,
                None,
                None,
            ),
            (
                "fountain-lake-school-board",
                "fountain-lake-school-district",
                "schools",
                "school_board",
                "Fountain Lake School District Board of Education",
                "Fountain Lake School Board",
                None,
                None,
                None,
            ),
            (
                "cutter-morning-star-school-board",
                "cutter-morning-star-school-district",
                "schools",
                "school_board",
                "Cutter-Morning Star School District Board of Education",
                "Cutter-Morning Star School Board",
                None,
                None,
                None,
            ),
            (
                "jessieville-school-board",
                "jessieville-school-district",
                "schools",
                "school_board",
                "Jessieville School District Board of Education",
                "Jessieville School Board",
                None,
                None,
                None,
            ),
            (
                "mountain-pine-school-board",
                "mountain-pine-school-district",
                "schools",
                "school_board",
                "Mountain Pine School District Board of Education",
                "Mountain Pine School Board",
                None,
                None,
                None,
            ),
            # Mississippi County
            (
                "mississippi-quorum-court",
                "mississippi-county",
                "county",
                "quorum_court",
                "Mississippi County Quorum Court",
                "Quorum Court",
                "https://www.mississippicountyar.org/upages.php?id=84",
                "jp_district",
                "The county has posted no quorum court journals online since July 2024.",
            ),
            (
                "blytheville-school-board",
                "blytheville-school-district",
                "schools",
                "school_board",
                "Blytheville School District Board of Education",
                "Blytheville School Board",
                None,
                "school_zone",
                "The district is under state authority. Its posted records show decisions by "
                "the Arkansas Commissioner of Education, not votes of a local board, and it has "
                "posted no board minutes since March 2025.",
            ),
            (
                "rivercrest-school-board",
                "rivercrest-school-district",
                "schools",
                "school_board",
                "Rivercrest School District Board of Education",
                "Rivercrest School Board",
                None,
                "school_zone",
                "The district posts no board agendas or minutes online.",
            ),
            # Little Rock
            (
                "pcssd-school-board",
                "pulaski-county-special-school-district",
                "schools",
                "school_board",
                "Pulaski County Special School District Board of Education",
                "PCSSD School Board",
                None,
                "school_zone",
                None,
            ),
        )
    ),
    BodyDef(
        "ar-house",
        "state-of-arkansas",
        "state",
        "state_house",
        "Arkansas House of Representatives",
        "State House",
        "https://arkleg.state.ar.us",
        None,
        "state_house",
        {
            "agendas": False,
            "minutes": False,
            "named_votes": True,
            "video": False,
            "note": "Votes come from the Arkansas General Assembly record.",
        },
    ),
    BodyDef(
        "ar-senate",
        "state-of-arkansas",
        "state",
        "state_senate",
        "Arkansas Senate",
        "State Senate",
        "https://arkleg.state.ar.us",
        None,
        "state_senate",
        {
            "agendas": False,
            "minutes": False,
            "named_votes": True,
            "video": False,
            "note": "Votes come from the Arkansas General Assembly record.",
        },
    ),
]

TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb"
AR_GIS = "https://gis.arkansas.gov/arcgis/rest/services/FEATURESERVICES/Boundaries/MapServer"


# Which body holds the seats in each district layer, by the feature attribute
# that names the government (city, county or school district).
SEAT_OWNERS: dict[str, tuple[str | None, dict[str, str]]] = {
    "city_ward": (
        "city_name",
        {
            "Russellville": "russellville-city-council",
            "Hot Springs": "hot-springs-board",
            "Blytheville": "blytheville-city-council",
            "Osceola": "osceola-city-council",
            "Little Rock": "little-rock-board",
        },
    ),
    "jp_district": (
        "county",
        {
            "Pope": "pope-quorum-court",
            "Garland": "garland-quorum-court",
            "Mississippi": "mississippi-quorum-court",
            "Pulaski": "pulaski-quorum-court",
        },
    ),
    "school_zone": (
        "unified",
        {
            "12060": "rsd-school-board",
            "03320": "blytheville-school-board",
            "10950": "osceola-school-board",
            "00029": "gosnell-school-board",
            "02550": "armorel-school-board",
            "00045": "rivercrest-school-board",
            "09000": "lrsd-school-board",
            "11850": "pcssd-school-board",
        },
    ),
    "state_house": (None, {"": "ar-house"}),
    "state_senate": (None, {"": "ar-senate"}),
}
SEAT_LAYERS = list(SEAT_OWNERS)


def seat_body(layer: str, props: dict | None) -> str | None:
    """Slug of the body whose seat a district feature is, from its attributes."""
    attr, owners = SEAT_OWNERS.get(layer, (None, {}))
    if attr is None:
        return owners.get("")
    lower = {k.lower(): v for k, v in (props or {}).items()}
    return owners.get(str(lower.get(attr) or ""))


def _in(field_name: str, values) -> str:
    return f"{field_name} IN ({', '.join(repr(str(v)) for v in values)})"


def _geoids(layer: str) -> str:
    return _in("GEOID", [j.geoid for j in JURISDICTIONS if j.boundary_layer == layer])


@dataclass(frozen=True)
class LayerDef:
    layer: str
    url: str  # ArcGIS layer query endpoint
    where: str
    publisher: str
    number_field: str | None
    label_field: str | None
    label_format: str  # used when label_field is None
    # Attributes joined with "-" make the feature's key. Ward and district
    # numbers repeat across cities and counties, so those keys name both.
    key_fields: tuple[str, ...]
    by_zip_extent: bool = False  # restrict to features crossing the zip's bounding box
    title: str = ""


LAYERS: list[LayerDef] = [
    LayerDef(
        "zcta",
        f"{TIGER}/PUMA_TAD_TAZ_UGA_ZCTA/MapServer/1/query",
        "ZCTA5='{zip}'",
        CENSUS_PUBLISHER,
        None,
        None,
        "ZIP Code {key}",
        ("ZCTA5",),
        title="Census ZIP Code Tabulation Area {zip}",
    ),
    LayerDef(
        "city",
        f"{TIGER}/tigerWMS_Current/MapServer/28/query",
        _geoids("city"),
        CENSUS_PUBLISHER,
        None,
        "NAME",
        "",
        ("GEOID",),
        title="Census place boundaries",
    ),
    LayerDef(
        "county",
        f"{TIGER}/tigerWMS_Current/MapServer/82/query",
        _geoids("county"),
        CENSUS_PUBLISHER,
        None,
        "NAME",
        "",
        ("GEOID",),
        title="Census county boundaries",
    ),
    LayerDef(
        "school_district",
        f"{TIGER}/tigerWMS_Current/MapServer/14/query",
        _geoids("school_district"),
        CENSUS_PUBLISHER,
        None,
        "NAME",
        "",
        ("GEOID",),
        title="Census unified school district boundaries",
    ),
    LayerDef(
        "state_house",
        f"{TIGER}/tigerWMS_Current/MapServer/58/query",
        "STATE='05'",
        CENSUS_PUBLISHER,
        "BASENAME",
        None,
        "House District {number}",
        ("GEOID",),
        by_zip_extent=True,
        title="Census state House districts (Arkansas)",
    ),
    LayerDef(
        "state_senate",
        f"{TIGER}/tigerWMS_Current/MapServer/56/query",
        "STATE='05'",
        CENSUS_PUBLISHER,
        "BASENAME",
        None,
        "Senate District {number}",
        ("GEOID",),
        by_zip_extent=True,
        title="Census state Senate districts (Arkansas)",
    ),
    LayerDef(
        "city_ward",
        f"{AR_GIS}/50/query",
        _in("city_name", SEAT_OWNERS["city_ward"][1]),
        AR_GIS_PUBLISHER,
        "ward_code",
        "ward",
        "",
        ("city_fips", "ward_code"),
        title="City wards",
    ),
    LayerDef(
        "jp_district",
        f"{AR_GIS}/19/query",
        _in("county", SEAT_OWNERS["jp_district"][1]),
        AR_GIS_PUBLISHER,
        "district",
        None,
        "District {number}",
        ("fips", "district"),
        title="Justice of the peace districts",
    ),
    LayerDef(
        "school_zone",
        f"{AR_GIS}/32/query",
        _in("unified", SEAT_OWNERS["school_zone"][1]),
        AR_GIS_PUBLISHER,
        "zone",
        None,
        "Zone {number}",
        ("unified", "zone"),
        title="School board zones",
    ),
]
