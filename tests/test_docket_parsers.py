"""Docket collectors and helpers, run against pages saved from the real sources.

Every fixture in tests/fixtures/docket was fetched from the live public site
(russellvillear.gov AgendaCenter, popecountyar.gov, BoardBook, YouTube feeds,
City Corporation's site and its SharePoint board packet folder)
in October 2026. Text fixtures are pdftotext output of the posted PDFs; the
council minutes fixture is the tesseract line output plus the two page images
that hold the roll-call grids. The Pope County journal fixtures
(pope_journal_*.txt.gz) are the ingester's own OCR (ocr.ocr_pdf) of the scanned
Journals of Proceedings the Pope County Clerk provided on 2026-10-19, OCR slips
included.
"""

from __future__ import annotations

import gzip
import io
import json
import uuid
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from legtrack_platform.docket import (
    for_you,
    freshness,
    geo,
    history,
    ingest,
    participation,
    summarize,
)
from legtrack_platform.docket.collectors import (
    boardbook,
    citycorp,
    civicplus,
    pope,
    pope_journal,
    youtube,
)
from legtrack_platform.docket.ocr import Line, Word, parse_pgm, pdf_created_at
from legtrack_platform.docket.parsing import find_date, find_money, find_time, name_key

FIX = Path(__file__).parent / "fixtures" / "docket"
AGENDA_CENTER = "https://www.russellvillear.gov/AgendaCenter"


def _text(name: str) -> str:
    return (FIX / name).read_text()


def _gz(name: str) -> str:
    return gzip.decompress((FIX / name).read_bytes()).decode()


# ---------------------------------------------------------------------------
# City of Russellville (CivicPlus AgendaCenter)
# ---------------------------------------------------------------------------


def test_agenda_center_lists_council_and_pc_rows():
    html = _gz("agenda_center.html.gz")
    council = civicplus.parse_agenda_center(html, 8, AGENDA_CENTER)
    pc = civicplus.parse_agenda_center(html, 3, AGENDA_CENTER)
    assert len(council) == 12
    assert len(pc) == 10
    top = council[0]
    assert top.file_key == "10152026-1184"
    assert top.meeting_date == date(2026, 10, 15)
    assert top.agenda_title == "City Council Meeting October 15, 2026"
    assert top.agenda_url.endswith("/AgendaCenter/ViewFile/Agenda/_10152026-1184")
    aug = next(r for r in council if r.file_key == "08202026-1172")
    assert aug.minutes_url is not None


def test_council_agenda_items():
    a = civicplus.parse_council_agenda(_text("council_agenda_2026-08-20.txt"))
    assert a.meeting_date == date(2026, 8, 20)
    assert len(a.items) == 33
    keys = [i.item_key for i in a.items]
    assert len(keys) == len(set(keys))
    procedural = [i for i in a.items if i.kind == "procedural"]
    assert len(procedural) == 9
    ob1 = next(i for i in a.items if i.item_key == "old-business:1")
    assert ob1.section == "Old Business"
    assert ob1.kind == "action"
    assert ob1.title.startswith("Consideration of an Ordinance Rezoning Certain Realty")
    assert ob1.sponsor == "Joshua Spence (ZONE-0326-000742)"
    assert [i.item_key for i in a.items if i.section == "New Business"] == [
        f"new-business:{n}" for n in range(1, 8)
    ]


def test_pc_agenda_keeps_source_numbering_and_case_numbers():
    a = civicplus.parse_pc_agenda(_text("agenda_2026-09-29.txt"))
    assert a.meeting_date == date(2026, 9, 29)
    assert a.start_time == time(17, 30)
    assert a.location_text == "City Hall Council Chambers"
    cases = [i for i in a.items if i.kind == "action"]
    assert [i.item_key for i in cases] == [
        "case:ISUB-0926-000831",
        "case:LSDV-0826-000821",
        "case:SPUP-0826-000817",
        "case:ZONE-0926-000828",
    ]
    # The posted agenda prints "Item 2" three times; we keep it as written.
    assert [i.number for i in cases] == ["1", "2", "2", "2"]


def test_pc_minutes_attendance_and_blocks():
    present, absent, blocks = civicplus.parse_pc_minutes(_text("pc_minutes_2026-06-04.txt"))
    assert ("Wendell Miller", "Chairman") in present
    assert len(present) == 8
    assert [n for n, _ in absent][:1] == ["Cheryl Monfee"]
    first = blocks[0]
    assert first.title.startswith("approval of the minutes for May 7, 2026")
    assert first.outcome is not None
    assert first.outcome.status == "passed"
    # PC minutes never list member votes, so no block carries a roll.
    assert all(not (b.outcome and b.outcome.roll) for b in blocks)


def _council_ocr() -> tuple[list[Line], dict]:
    raw = json.loads(_gz("council_minutes_2026-08-20_lines.json.gz"))
    lines = [
        Line(
            page=r["page"],
            top=r["top"],
            bottom=r["bottom"],
            words=[Word(**w) for w in r["words"]],
            anchor_top=r["anchor_top"],
            anchor_bottom=r["anchor_bottom"],
        )
        for r in raw
    ]
    pages = {
        n: parse_pgm(
            gzip.decompress((FIX / f"council_minutes_2026-08-20_p{n}.pgm.gz").read_bytes())
        )
        for n in (8, 9)
    }
    return lines, pages


def test_council_minutes_named_votes_from_grid():
    lines, pages = _council_ocr()
    blocks = civicplus.parse_council_minutes(lines, pages)
    by_key = {(b.section, b.number): b for b in blocks}
    ob1 = by_key[("Old Business", "1")].outcome
    assert ob1.status == "failed"
    assert (ob1.yes, ob1.no) == (0, 8)
    assert ob1.vote_kind == "named"
    assert len(ob1.roll) == 8
    assert all(pos == "no" for _, pos in ob1.roll)
    for n in ("2", "3"):
        o = by_key[("Old Business", n)].outcome
        assert o.status == "passed"
        assert (o.yes, o.no) == (8, 0)
        assert o.vote_kind == "named"
        assert len(o.roll) == 8


def test_council_minutes_without_page_images_never_guess_a_roll():
    lines, _ = _council_ocr()
    blocks = civicplus.parse_council_minutes(lines, {})
    assert all(not (b.outcome and b.outcome.roll) for b in blocks)


def test_council_minutes_match_agenda_items():
    agenda = civicplus.parse_council_agenda(_text("council_agenda_2026-08-20.txt"))
    lines, pages = _council_ocr()
    matched = civicplus.match_blocks(agenda.items, civicplus.parse_council_minutes(lines, pages))
    assert matched["old-business:1"].outcome.status == "failed"
    assert matched["old-business:2"].outcome.status == "passed"


def test_mayor_from_council_members_page():
    assert civicplus.parse_mayor(_gz("council_members_446.html.gz")) == "Fred Teague"
    assert civicplus.parse_mayor(_gz("council_roster.html.gz")) is None


def test_council_public_comment_rules_quoted_from_the_rules_of_procedure():
    facts = participation.council_rules(_gz("council_rules_15th_text.txt.gz"))
    by = {f["topic"]: f for f in facts}
    assert list(by) == ["sign_up", "speaking_time", "agenda_meeting"]
    assert by["sign_up"]["text"].startswith("Each person desiring to speak on an Agenda item")
    assert "City Clerk-Treasurer" in by["sign_up"]["text"]
    assert "three (3) minutes" in by["speaking_time"]["text"]
    assert "first ten (10) persons" in by["agenda_meeting"]["text"]
    assert all(f["source_url"] == participation.COUNCIL_RULES for f in facts)
    # no rules text, no facts
    assert participation.council_rules("") == []


def test_school_board_public_comment_procedures():
    facts = participation.school_comment(_text("rsd_public_comment_text.txt"))
    by = {f["topic"]: f["text"] for f in facts}
    assert list(by) == ["who", "sign_up", "speaking_time", "when"]
    assert by["who"].endswith("3. District employees.")
    assert "at least 15 minutes prior" in by["sign_up"]
    assert by["speaking_time"] == (
        "Individuals who sign up to provide public comment shall have three (3) minutes."
    )
    assert by["when"].startswith("a. Individuals who have not signed up")
    # the Act 902 text that precedes the procedures is not quoted as district rules
    assert participation.school_comment("SECTION 1. Arkansas Code") == []


def test_where_and_watch_from_city_pages():
    council = participation.council_page(_gz("council_members_446.html.gz"), ingest.COUNCIL_MEMBERS)
    assert [(f["topic"], f["text"]) for f in council] == [
        ("where", "City Council Chambers, City Hall"),
        ("watch", "Meetings may be viewed on YouTube, Facebook, or local cable channel 3."),
    ]
    pc = participation.pc_page(_gz("pc_page_214.html.gz"), ingest.PC_PAGE)
    assert [(f["topic"], f["text"]) for f in pc] == [
        ("where", "City Hall, 203 S. Commerce Ave., Russellville, AR 72801")
    ]
    assert participation.pc_page(_gz("council_roster.html.gz"), ingest.PC_PAGE) == []


def test_council_roster():
    schedule, members = civicplus.parse_council_roster(_gz("council_roster.html.gz"))
    assert schedule == "Meets the 3rd Thursday of each month, 6 p.m."
    assert len(members) == 8
    first = members[0]
    assert (first.full_name, first.seat_label) == ("Nathan George", "Ward 1, Position 1")
    assert {m.seat_number for m in members} == {"1", "2", "3", "4"}


# ---------------------------------------------------------------------------
# Pope County Quorum Court
# ---------------------------------------------------------------------------


def test_pope_calendar_entry():
    e = pope.parse_calendar_entry(
        _gz("pope_calendar_cv101.html.gz"), 101, "https://www.popecountyar.gov/"
    )
    assert e is not None
    assert e.meeting_date == date(2026, 6, 4)
    assert e.start_time == time(17, 30)
    assert e.agenda_urls == ["https://www.popecountyar.gov/plugins/show_image.php?id=1751"]


def test_pope_calendar_listing_finds_upcoming_meetings():
    # Saved 2026-10-18. Dec 10 (166) is filed under the agenda-deadline
    # category but titled as a meeting; 164 is a deadline that names meetings.
    ids = pope.parse_calendar_listing(_gz("pope_calendar_listing.html.gz"))
    assert ids == [111, 166, 155]


def test_pope_agenda_items_and_sponsors():
    a = pope.parse_pope_agenda(_text("pope_agenda_a1853.txt"))
    assert a.meeting_date == date(2026, 10, 1)
    assert a.start_time == time(17, 30)
    new = [i for i in a.items if i.section == "New Business"]
    assert [i.number for i in new] == ["1", "2", "3", "4", "5"]
    assert [i.sponsor for i in new[:4]] == [
        "JUSTICE SPARKS",
        "JUSTICE SOWERS",
        "JUSTICE SOWERS",
        "JUSTICE HEFLIN",
    ]
    assert new[0].title == (
        "AN ORDINANCE APPROPRIATING $39,559.91 FROM THE GENERAL FUND FOR THE "
        "ELECTION COMMISSION AND TREASURER\u2019S DEPARTMENTS."
    )
    assert new[4].kind == "info"
    assert new[4].sponsor is None


def test_pope_jp_roster():
    members = pope.parse_jp_roster(_gz("pope_jp_roster.html.gz"))
    assert len(members) == 13
    assert (members[0].full_name, members[0].district) == ("Phillip Haney", "1")
    assert sorted(int(m.district) for m in members) == list(range(1, 14))


# The 13 justices on the county roster (pope_jp_roster.html.gz).
POPE_ROSTER = [m.full_name for m in pope.parse_jp_roster(_gz("pope_jp_roster.html.gz"))]


def _journal(day: str, roster: list[str] | None = POPE_ROSTER) -> pope_journal.ParsedJournal:
    return pope_journal.parse_journal(_gz(f"pope_journal_{day}.txt.gz"), roster)


def _jitem(j: pope_journal.ParsedJournal, key: str) -> pope_journal.JournalItem:
    return next(x for x in j.items if x.item.item_key == key)


def _votes(oc, position: str) -> list[str]:
    return sorted(n for n, p in oc.roll if p == position)


def test_pope_journal_regular_meeting_with_late_item():
    j = _journal("2026-09-10")
    assert (j.meeting_date, j.kind, j.amended, j.start_time) == (
        date(2026, 9, 10),
        "regular",
        False,
        time(17, 30),
    )
    assert len(j.present) == 12
    assert j.absent == ["Doug Skelton"]
    # Attendance takes the roster's spelling ("Philip" in the journal).
    assert "Phillip Haney" in j.present
    assert [x.item.item_key for x in j.items] == [
        "journal:minutes",
        "journal:unfinished",
        "journal:item-1",
        "journal:item-2",
        "journal:item-3",
        "journal:item-4",
        "journal:item-5",
        "journal:late-item",
        "journal:item-6",
    ]
    minutes = _jitem(j, "journal:minutes")
    assert minutes.item.kind == "procedural"
    assert minutes.item.title == "Approve the Journal of Proceedings for August 6, 2026"
    assert (minutes.outcome.status, minutes.outcome.vote_kind) == ("passed", "voice")
    fix = _jitem(j, "journal:unfinished")
    assert fix.item.kind == "procedural"
    assert fix.item.title.startswith(
        "Vote to amend the Journal of Proceedings dated January 8, 2026"
    )
    one = _jitem(j, "journal:item-1")
    assert one.item.kind == "action"
    assert one.item.number == "1"
    assert one.item.case_numbers == ["2026-O-040"]
    assert one.item.sponsor == "Justice Wilbanks"
    assert one.item.title.startswith(
        "Ordinance appropriating $50,000.00 from the Surplus Investment Fund"
    )
    oc = one.outcome
    assert (oc.status, oc.label, oc.vote_kind) == ("passed", "Passed 12-0", "named")
    assert (oc.yes, oc.no, oc.abstain, oc.absent) == (12, 0, 0, 1)
    assert _votes(oc, "absent") == ["Doug Skelton"]
    assert oc.as_written.startswith("Justice Wilbanks presented the Ordinance")
    assert oc.as_written.endswith("Thus Ordinance 2026-0-040 was adopted.")
    # A notification is not voted on.
    five = _jitem(j, "journal:item-5")
    assert (five.item.kind, five.outcome) == ("info", None)
    late = _jitem(j, "journal:late-item")
    assert late.item.kind == "procedural"
    assert late.outcome.label == "Passed 12-0"
    six = _jitem(j, "journal:item-6")
    assert six.item.title.startswith("Ordinance enacting an exemption from competitive bidding")
    assert six.outcome.label == "Passed 12-0"
    assert j.notes == []


def test_pope_journal_special_meeting_skips_candidate_votes():
    j = _journal("2026-07-23")
    assert (j.meeting_date, j.kind) == (date(2026, 7, 23), "special")
    assert j.absent == []
    # The three candidate roll calls come before "Item one"; only the
    # resolution itself is an item.
    assert [x.item.item_key for x in j.items] == ["journal:item-1"]
    one = j.items[0]
    assert one.item.case_numbers == ["2026-R-007"]
    assert one.item.title.startswith("Resolution appointing Luke Duffield")
    oc = one.outcome
    assert (oc.status, oc.label) == ("passed", "Passed 12-0")
    assert (oc.yes, oc.no, oc.abstain, oc.absent) == (12, 0, 1, 0)
    # OCR printed "vy" for Ivy.
    assert _votes(oc, "abstain") == ["David Ivy"]
    assert j.notes == ["New Business: votes before the first numbered item are not stored"]


def test_pope_journal_amended_january_corrects_the_minutes_date():
    amended = _journal("2026-01-08")
    original = _journal("2026-01-08-original")
    assert amended.amended and not original.amended
    # The court amended this journal on 2026-09-10 to fix the minutes date.
    assert amended.items[0].item.title == "Approve the Journal of Proceedings for December 11, 2025"
    assert original.items[0].item.title == (
        "Approve the Journal of Proceedings for December 31, 2025"
    )
    # "directly following the Personnel/Budget Committee Meeting held at 5:30"
    # is not the court's own start time.
    assert amended.start_time is None
    assert amended.absent == ["Jamie Jackson", "Jordan Sowers"]
    one = _jitem(amended, "journal:item-1")
    assert one.outcome.label == "Passed 11-0"
    assert _votes(one.outcome, "absent") == ["Jamie Jackson", "Jordan Sowers"]


def test_pope_journal_organizational_meeting():
    j = _journal("2025-01-01")
    assert (j.meeting_date, j.kind, j.start_time) == (date(2025, 1, 1), "organizational", time(13))
    # Lane Scott served in 2025 and is not on today's roster; he keeps the
    # journal's spelling and is never dropped.
    assert "Lane Scott" in j.present
    minutes = _jitem(j, "journal:minutes")
    assert (minutes.outcome.status, minutes.outcome.label) == ("passed", "Passed by voice vote")
    assert _jitem(j, "journal:item-1").item.kind == "info"
    # Elections of the chair and co-chair by voice vote.
    three = _jitem(j, "journal:item-3").outcome
    assert (three.status, three.vote_kind, three.yes) == ("passed", "voice", None)
    # "(Justice Scott had stepped out and was not present to vote)"
    five = _jitem(j, "journal:item-5").outcome
    assert five.label == "Passed 11-0"
    assert _votes(five, "absent") == ["Jordan Sowers", "Lane Scott"]
    # The draft ordinance pages after "adjourned at" are not items.
    assert len(j.items) == 11


def test_pope_journal_amendment_then_passage():
    j = _journal("2025-05-01")
    two = _jitem(j, "journal:item-2").outcome
    assert (two.status, two.label) == ("passed", "Passed as amended 13-0")
    # 2025 journals approve the prior journal without stating a vote.
    assert _jitem(j, "journal:minutes").outcome is None


def test_pope_journal_suspended_rules_and_withdrawn_items():
    j = _journal("2025-08-07")
    three = _jitem(j, "journal:item-3")
    assert (three.item.kind, three.outcome.status, three.outcome.label) == (
        "action",
        "withdrawn",
        "Withdrawn",
    )
    assert three.outcome.roll == []
    # Two votes to suspend the rules, then the vote for passage decides.
    four = _jitem(j, "journal:item-4").outcome
    assert (four.status, four.label) == ("passed", "Passed 11-0")
    assert _votes(four, "absent") == ["Suzanne McCall"]

    j = _journal("2025-09-11")
    assert _jitem(j, "journal:item-7").outcome.status == "withdrawn"
    ten = _jitem(j, "journal:item-10").outcome
    assert (ten.status, ten.label) == ("postponed", "Postponed, 11-0")


def test_pope_journal_never_stores_a_roll_call_with_a_name_twice():
    j = _journal("2025-07-10")
    five = _jitem(j, "journal:item-5").outcome
    six = _jitem(j, "journal:item-6").outcome
    # The journal prints McCall twice in item five and Motley twice in item six.
    for oc in (five, six):
        assert (oc.status, oc.label, oc.roll, oc.yes) == ("passed", "Passed", [], None)
    assert "item 5: roll call lists Suzanne McCall twice; votes not stored" in j.notes
    assert "item 6: roll call lists Margaret Motley twice; votes not stored" in j.notes
    # The vacant District 11 seat is not a member.
    assert j.absent == ["Jordan Sowers", "Ronnie Wilbanks"]
    # The second "Item six" (a notice) keeps its own key.
    assert _jitem(j, "journal:item-6#2").item.kind == "info"


def test_pope_journal_several_candidate_votes_keep_the_result_without_counts():
    j = _journal("2025-12-11")
    twelve = _jitem(j, "journal:item-12").outcome
    assert (twelve.status, twelve.label, twelve.roll) == ("passed", "Passed", [])
    assert "item 12: several votes recorded; result kept without counts" in j.notes
    assert "item 9: roll call lists Blake Tarpley twice; votes not stored" in j.notes


def test_pope_journal_reads_through_ocr_slips():
    j = _journal("2026-08-06")
    # "made a mation", "McCaI-I", "Céntu", "thttenburg", "apprbved".
    assert _jitem(j, "journal:minutes").outcome.status == "passed"
    assert j.absent == ["Jackie Heflin", "Suzanne McCall", "Jordan Sowers"]
    three = _jitem(j, "journal:item-3").outcome
    assert three.label == "Passed 10-0"
    four = _jitem(j, "journal:item-4")
    assert four.outcome.label == "Passed 10-0"
    # "Resolution 2026-0-008": the letter disagrees with the word, so no number.
    assert four.item.case_numbers == []

    # Without a roster the journal's own spelling stands, OCR slips undone.
    bare = _journal("2026-08-06", roster=None)
    assert "Philip Haney" in bare.present
    assert bare.absent == ["Jackie Heflin", "Suzanne McCall", "Jordan Sowers"]


def test_pope_journal_late_item_announced_by_the_judge():
    j = _journal("2026-04-02")
    keys = [x.item.item_key for x in j.items]
    assert keys.index("journal:late-item") == keys.index("journal:item-10") - 1
    assert "journal:late-item#2" not in keys
    assert _jitem(j, "journal:late-item").outcome.label == "Passed 13-0"
    assert _jitem(j, "journal:item-10").outcome.label == "Passed 13-0"


def test_pope_journal_roll_call_names_match_only_with_small_ocr_slips():
    names = ["David Ivy", "Suzanne McCall", "Tim Whittenburg", "Leo Cantu"]
    assert pope_journal.match_last("lvy", names) == "David Ivy"
    assert pope_journal.match_last("McCaI'l", names) == "Suzanne McCall"
    assert pope_journal.match_last("Wittenburg", names) == "Tim Whittenburg"
    assert pope_journal.match_last("Scott", names) is None
    assert pope_journal.match_last("Cantrell", names) is None


# ---------------------------------------------------------------------------
# City Corporation (water and sewer board packets)
# ---------------------------------------------------------------------------


def test_citycorp_folder_listing():
    files, folders = citycorp.parse_folder(json.loads(_gz("citycorp_folder_2026.json.gz")))
    assert [f.name for f in files] == ["October Board Packet.pdf"]
    assert (
        files[0].path == "/bp/Shared Documents/Website/Board Packets/2026/October Board Packet.pdf"
    )
    assert folders == ["/bp/Shared Documents/Website/Board Packets/2026/Previous Packets"]
    assert ingest.citycorp_title(files[0]) == "October Board Packet (2026)"
    url = ingest.citycorp_public_url(files[0])
    assert url.startswith(ingest.CITYCORP_PACKETS + "#")
    assert url.endswith("/2026/October%20Board%20Packet.pdf")


def test_citycorp_agenda_october_2026():
    a = citycorp.parse_packet_agenda(_gz("citycorp_packet_2026-10.txt.gz"))
    assert a.title == "City Corporation Board Meeting"
    assert (a.meeting_date, a.start_time) == (date(2026, 10, 20), time(16, 0))
    assert a.location_name == (
        "Maintenance Building/Pavilion, Huckleberry Creek Reservoir - Dover, Arkansas"
    )
    assert a.location_address is None
    assert [i.number for i in a.items] == ["1", "2", "3", "4a", "4b", "4c", "4d", "5a", "6a", "7"]
    by = {i.number: i for i in a.items}
    assert by["4a"].section == "Unfinished Business"
    assert by["4a"].kind == "info"
    # Placeholders and the next-meeting line are not decisions.
    assert {by[n].kind for n in ("2", "4d", "5a", "6a", "7")} == {"procedural"}
    assert by["6a"].title == (
        "Next Meeting Time and Place: November 17th at 4:00 \u2013 Main Office Conference Room"
    )


def test_citycorp_draft_minutes_september_2026():
    (m,) = citycorp.parse_packet_minutes(_gz("citycorp_packet_2026-10.txt.gz"))
    assert (m.meeting_date, m.start_time) == (date(2026, 9, 15), time(16, 0))
    assert m.directors_present == [
        "Todd Meimerstorf",
        "Adam Anderson",
        "Jared Wood",
        "Jerry Bradford",
    ]
    assert set(m.outcomes) == {
        "minutes:review-and-consideration-of-august-2026-minutes",
        "minutes:appointment-of-board-selection-committee",
    }
    oc = m.outcomes["minutes:appointment-of-board-selection-committee"]
    assert (oc.status, oc.label, oc.vote_kind) == ("passed", "Passed unanimously", "unanimous")
    assert (oc.yes, oc.no) == (None, None)
    # Kept exactly as written, typos included.
    assert oc.as_written == (
        "Jerry Bradford made a motion to chaired by the sitting Vice Chairman and also included "
        "the other members of the board with the exception of the sitting Chairman. Jarde Wood "
        "seconded. There being no nays, the motion passed unanimously."
    )
    # Adjourning is not an outcome.
    assert "minutes:adjourn" not in m.outcomes


def test_citycorp_minutes_match_the_agenda_they_follow():
    agenda = citycorp.parse_packet_agenda(_gz("citycorp_packet_2026-09.txt.gz"))
    (m,) = citycorp.parse_packet_minutes(_gz("citycorp_packet_2026-10.txt.gz"))
    assert agenda.meeting_date == m.meeting_date
    matched = citycorp.match_minutes(agenda.items, m.items)
    by = {i.item_key: i for i in agenda.items}
    assert by[matched["minutes:appointment-of-board-selection-committee"]].title == (
        "Appointment of Board Member Selection Committee"
    )
    assert matched["minutes:review-and-consideration-of-august-2026-minutes"] == "agenda:2"
    # "General Manager's Report" is not close to any agenda title.
    assert "minutes:general-manager-s-report" not in matched


def test_citycorp_minutes_with_form_feed_glyphs_and_no_blank_lines():
    # This packet maps "f" to a form feed and runs paragraphs together.
    (m,) = citycorp.parse_packet_minutes(_gz("citycorp_packet_2025-02.txt.gz"))
    assert m.meeting_date == date(2025, 1, 21)
    assert m.location_text == "Main Office Conference Room"
    assert m.directors_present[0] == "Hector Santillan"
    assert len(m.directors_present) == 6
    keys = [i.item_key for i in m.items]
    assert "minutes:election-of-the-2025-city-corporation-board-of-d" in keys
    assert len(m.outcomes) == 4
    cmar = m.outcomes["minutes:consideration-of-cmar-contract-with-van-horn-con"]
    assert "GMP amount of $787,484.00 for a metal storage building" in cmar.as_written


def test_citycorp_abstention_stays_in_the_item_text():
    (m,) = citycorp.parse_packet_minutes(_gz("citycorp_packet_2025-06.txt.gz"))
    item = next(i for i in m.items if "Banking" in i.title)
    assert item.text.startswith("Jared Wood abstained from discussion and vote.")
    oc = m.outcomes[item.item_key]
    assert oc.as_written.startswith("Adam Anderson made a motion to accept the banking proposal")
    assert oc.as_written.endswith("the motion passed unanimously.")


def test_citycorp_two_meetings_on_one_day():
    early, regular = citycorp.parse_packet_minutes(_gz("citycorp_packet_2026-08.txt.gz"))
    assert (early.meeting_date, early.start_time) == (date(2026, 7, 28), time(15, 0))
    assert [i.title for i in early.items] == ["Rate Study Presentation"]
    assert early.outcomes == {}
    assert ingest.citycorp_key(early.meeting_date, early.start_time) == "2026-07-28T15:00"
    assert ingest.citycorp_key(regular.meeting_date, regular.start_time) == "2026-07-28T16:00"
    session = regular.outcomes["minutes:executive-session"]
    assert session.as_written.endswith(
        "Jerry Bradford made a motion to accept the evaluation of the CEO as presented. "
        "Adam Anderson seconded. There being no nays, the motion passed unanimously."
    )


def test_citycorp_item_memos():
    memos = citycorp.parse_item_memos(_gz("citycorp_packet_2025-06.txt.gz"))
    assert set(memos) == {"4a", "4b", "5a"}
    assert memos["5a"].startswith(
        "Item Description: Consideration of a change order to the Highway 7 South Tank "
        "Rehabilitation project contracted with Kimery Painting."
    )
    assert "\n\nRecommendation:" in memos["5a"]


def test_citycorp_board_roster():
    assert citycorp.parse_board_roster(_gz("citycorp_administration.html.gz")) == [
        ("Todd Meimerstorf", "Chairman"),
        ("Adam Anderson", "Vice Chairman"),
        ("Preston Rood", "Secretary"),
        ("Jared Wood", "Senior Member"),
        ("Jerry Bradford", "Junior Member"),
    ]


def test_pope_youtube_rejects_misdated_uploads():
    videos = youtube.parse_feed(_text("pope_youtube_feed.xml"))
    qc = r"Quorum Court Meeting"
    hit = youtube.match_video(videos, date(2026, 9, 10), qc, exclude=r"Committee")
    assert hit is not None
    assert hit.title == "Pope County Quorum Court Meeting - September 10th, 2026"
    # Uploaded 2026-03-31 but titled with a future date: never attached.
    assert youtube.match_video(videos, date(2026, 10, 1), qc, exclude=r"Committee") is None
    assert youtube.match_video(videos, date(2026, 12, 10), qc, exclude=r"Committee") is None


def test_city_youtube_picks_council_not_committee():
    videos = youtube.parse_feed(_text("city_youtube_feed.xml"))
    hit = youtube.match_video(
        videos, date(2026, 8, 20), r"City Council Meeting", exclude=r"Committee"
    )
    assert hit is not None
    assert hit.title == "August 20, 2026 City Council Meeting"
    assert hit.url == f"https://www.youtube.com/watch?v={hit.video_id}"


# ---------------------------------------------------------------------------
# Russellville School District (BoardBook)
# ---------------------------------------------------------------------------


def test_boardbook_org_page():
    meetings = boardbook.parse_org_page(_gz("boardbook_org.html.gz"))
    assert len(meetings) == 44
    m = meetings[0]
    assert m.meeting_id == "750937"
    assert m.meeting_date == date(2026, 10, 20)
    assert m.start_time == time(17, 0)
    assert m.title == "Regular Board Meeting"


def test_boardbook_agenda_page():
    a = boardbook.parse_agenda_page(_gz("boardbook_agenda_750937.html.gz"))
    assert a.meeting_date == date(2026, 10, 20)
    first = a.items[0]
    assert (first.item_key, first.number, first.kind) == ("bb:18350785", "1.1", "procedural")
    consent = [i for i in a.items if i.section == "Consent Agenda"]
    assert consent[0].number == "7.1"
    # "Consider approving minutes from the September 15, 2026, Regular Board
    # Meeting" is housekeeping, not a decision for residents.
    assert consent[0].kind == "procedural"
    assert consent[1].kind == "action"


def test_boardbook_minutes_pdf_link():
    url = boardbook.minutes_pdf_url(_gz("boardbook_minutes_page_750933.html.gz"))
    assert url == "https://meetings.boardbook.org/Documents/DownloadPDF/14431263?org=2994"


def test_boardbook_minutes_named_votes():
    m = boardbook.parse_board_minutes(_text("boardbook_minutes_2026-08-11.txt"))
    assert len(m.attendance) == 7
    assert all(status == "present" for _, status in m.attendance)
    consent = m.motions[0]
    assert consent.applies_to == ["6.1", "6.2", "6.3", "6.4"]
    assert consent.outcome.label == "Passed 7-0"
    assert consent.outcome.vote_kind == "named"
    assert len(consent.outcome.roll) == 7
    personnel = m.motions[1]
    assert personnel.applies_to == ["8.1"]
    assert (personnel.outcome.yes, personnel.outcome.no) == (6, 1)
    nays = [name for name, pos in personnel.outcome.roll if pos == "no"]
    assert len(nays) == 1


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_find_money_keeps_amounts_as_written():
    got = find_money("AN ORDINANCE APPROPRIATING $39,559.91 FROM THE GENERAL FUND and $5,400.00")
    assert [(m.amount_cents, m.as_written) for m in got] == [
        (3955991, "$39,559.91"),
        (540000, "$5,400.00"),
    ]
    assert find_money("Ordinance No: 1783") == []


def test_dates_times_and_names():
    assert find_date("Pope County Quorum Court Meeting - September 10th, 2026") == date(2026, 9, 10)
    assert find_time("5:30 P.M. THURSDAY") == time(17, 30)
    assert name_key("Breanne  Davis") == name_key("breanne davis")


def test_geo_contains_and_share():
    square = {"type": "Polygon", "coordinates": [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]}
    left = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 2], [0, 2], [0, 0]]]}
    assert geo.contains(square, 1, 1)
    assert not geo.contains(square, 3, 1)
    assert geo.bbox(square) == [0, 0, 2, 2]
    assert abs(geo.share_inside(square, left) - 0.5) < 0.05
    assert geo.centroid(square) == (1, 1)


def test_summary_grounding_and_thin_check():
    src = "AN ORDINANCE APPROPRIATING $5,400.00 FROM THE COUNTY LIBRARY FUND"
    assert summarize.grounded("Spend $5,400 from the library fund", src)
    assert not summarize.grounded("Spend $54,000 from the library fund", src)
    assert summarize.is_thin("procedural", "Roll Call", None)
    assert summarize.is_thin("action", "Appropriation", "Appropriation")
    assert not summarize.is_thin(
        "action",
        "x",
        "Consideration of a Resolution Accepting a BID From Western Millwright for the "
        "replacement of pumps at the water plant",
    )


# Real posted items from the Russellville City Council and Planning Commission agendas.
ZONING = (
    "Consideration of an Ordinance Amending the Current Zoning Code for the City of "
    "Russellville, Arkansas, Adopted by Ordinance No. 2443 and for Other Purposes. Submitted "
    "by the Planning Commission. Second of Three Readings"
)
EASEMENT = (
    "Consideration of an Ordinance Vacating and Abandoning a Public Utility Easement at 3100 "
    "East Main Street, City of Russellville, Arkansas and for Other Purposes. Submitted by the "
    "Planning Commission. **Requesting that this be read 1 time only with NO Emergency Clause"
)
REZONE = (
    "Rezoning a property from M-2 to WN, located along the 400 Block of Chesty Puller DR. "
    "Submitted by Barrett & Associates on behalf of Real Practices Inc. (ZONE-0726-000804)"
)
COUNCIL = "Russellville City Council"


def test_problems_accepts_faithful_rewrites():
    ok = [
        (
            "Amend the zoning code. The Russellville City Council will "
            "consider an ordinance to amend the zoning code. This is the second of three readings.",
            ZONING,
        ),
        (
            "Vacating a utility easement on East Main Street. The council will consider it. "
            "The Planning Commission asks that it be read one time only.",
            EASEMENT,
        ),
        (
            "Rezoning on Chesty Puller Drive. Barrett & Associates submitted it for Real "
            "Practices Inc. The case is ZONE-0726-000804.",
            REZONE,
        ),
    ]
    for out, src in ok:
        assert summarize.problems(out, summarize.source_text(src, None), COUNCIL) == [], out


def test_problems_rejects_invented_facts():
    src = summarize.source_text(ZONING, None)
    cases = {
        "The ordinance was adopted by Ordinance No. 2443.": "decision was adopted",
        "The council voted to amend the zoning code.": "vote word voted",
        "The council unanimously supports the zoning change.": "vote word unanimously",
        "The change affects two neighborhoods.": "count word two",
        "The council will consider the zoning code tonight.": "date word tonight",
        "Mayor Fred Teague asked the council to amend the zoning code.": "name Fred",
        "The zoning code changes on March 3.": "number 3",
        "The RSD asked for a zoning change.": "name RSD",
    }
    for out, want in cases.items():
        assert want in summarize.problems(out, src, COUNCIL), out


def test_last_object_takes_the_models_final_answer():
    reply = '{"errors": ["x is fine, no error"]}\n\nWait, I need to correct that.\n\n{"errors": []}'
    assert summarize._last_object(reply) == {"errors": []}
    assert summarize._last_object('```json\n{"errors": [{"a": 1}]}\n```') == {"errors": [{"a": 1}]}


def _openrouter(replies: list[str], status: int = 200):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["model"])
        content = replies[len(calls) - 1]
        return httpx.Response(status, json={"choices": [{"message": {"content": content}}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), calls


def _rewrite(client, verify_model="checker"):
    return summarize.rewrite(
        client,
        api_key="test",
        model="writer",
        kind="action",
        title=ZONING,
        text=None,
        body_name=COUNCIL,
        verify_model=verify_model,
    )


GOOD = json.dumps(
    {
        "title": "Amend the zoning code",
        "summary": "The Russellville City Council will consider an ordinance to amend the "
        "current zoning code. This is the second of three readings.",
    }
)


@pytest.mark.asyncio
async def test_rewrite_kept_only_when_verifier_finds_nothing():
    client, calls = _openrouter([GOOD, '{"errors": []}'])
    p = await _rewrite(client)
    assert (p.method, calls) == ("ai_from_source", ["writer", "checker"])
    assert p.title == "Amend the zoning code"

    nope = '{"errors": ["The source does not say this."]}'
    client, calls = _openrouter(
        [GOOD, nope, GOOD, nope, '{"title": "Amend the zoning code ordinance"}', nope]
    )
    p = await _rewrite(client)
    assert (p.method, p.title, p.summary) == ("as_posted", ZONING, None)
    assert p.input_sha  # a rejection is cached
    # One retry told why, then the long posted title's one short-title try,
    # recorded by model.
    assert (calls, p.model) == (["writer", "checker"] * 3, "writer")


@pytest.mark.asyncio
async def test_long_title_gets_a_verified_short_title_when_the_full_rewrite_fails():
    nope = '{"errors": ["The summary adds a reason."]}'
    short = '{"title": "Amend the zoning code"}'
    client, calls = _openrouter([GOOD, nope, GOOD, nope, short, '{"errors": []}'])
    p = await _rewrite(client)
    assert (p.method, p.title, p.summary) == (
        "ai_from_source",
        "Amend the zoning code",
        None,
    )
    assert calls == ["writer", "checker"] * 3


@pytest.mark.asyncio
async def test_verifier_errors_it_takes_back_do_not_count():
    take_back = (
        '{"errors": ["The rewrite omits the recommendation but does not contradict it,'
        ' so no error there."]}'
    )
    client, _ = _openrouter([GOOD, take_back])
    p = await _rewrite(client)
    assert p.method == "ai_from_source"


@pytest.mark.asyncio
async def test_rewrite_rejects_titles_over_twelve_words():
    wordy = json.dumps(
        {
            "title": "Amend the zoning code for the City of Russellville"
            " Arkansas and other matters too",
            "summary": "The Russellville City Council will consider an ordinance to amend the"
            " current zoning code.",
        }
    )
    client, calls = _openrouter([wordy, '{"title": "Amend the zoning code"}'])
    p = await _rewrite(client, verify_model="")
    assert (p.method, p.title, calls) == (
        "ai_from_source",
        "Amend the zoning code",
        ["writer", "writer"],
    )


@pytest.mark.asyncio
async def test_rewrite_failures_are_not_cached():
    client, _ = _openrouter([GOOD, "not json"])
    p = await _rewrite(client)
    assert (p.method, p.input_sha) == ("as_posted", "")
    client, calls = _openrouter(["{}"], status=503)
    p = await _rewrite(client)
    assert (p.method, p.input_sha, calls) == ("as_posted", "", ["writer"])


@pytest.mark.asyncio
async def test_rewrite_rejects_decision_language_before_verifying():
    bad = json.dumps({"title": "Zoning code", "summary": "The ordinance was adopted."})
    adopted = '{"title": "Zoning code was adopted"}'
    client, calls = _openrouter([bad, adopted, adopted])
    p = await _rewrite(client)
    assert (p.method, calls) == ("as_posted", ["writer", "writer", "writer"])


# Real posted titles from the Russellville agendas.
DAMASCUS_ORD = (
    "Consideration of an Ordinance Accepting the Dedication of Right of Ways and Easements to "
    "the City of Russellville, Arkansas, in the Plat of the Damascus Road Addition Minor "
    "Subdivision Plat for 118-120 Damascus Road and Other Purposes. Submitted by Barrett & "
    "Associates on behalf of D&T Investors LLC."
)
DAMASCUS_PLAT = (
    "Minor Plat for the Damascus Road Addition located at 118-120 Damascus Rd. Submitted by "
    "Barrett & Associates on behalf of D&T Investors LLC. (ISUB-0226-000725)"
)
CLUB = (
    "Consideration of an Ordinance Approving the Private Club Permit for Backwoods Sports Bar & "
    "Grill, as Required for the State Private Club Permit Application for the Arkansas Alcoholic "
    "Beverage Control Division Per Arkansas Code Annotated §3-9-222 as Amended. Sponsored "
    "by Finance Department"
)
FLOOD = (
    "Consider approving Dwight Elementary Flood Insurance with Mark V. Williamson Co., "
    "underwritten by both Wright Flood Insurance Co., and Tokio Marine Highland for the {} "
    "School Year."
)
MAIN_STREET = (
    "Consideration of the reimbursement request from Main Street Russellville for First "
    "Quarter 2026 in the amount of $15,000.00."
)


def _keys(title, kind="action", cases=None, location=None, text=None):
    return history.item_keys(title, text, kind, cases, location)


def test_history_links_readings_of_one_ordinance():
    first = _keys(CLUB)
    second = _keys(CLUB + ". Second and Final Reading")
    assert history.match(second, "council", first, "council") == {
        "kind": "ordinance",
        "value": None,
    }
    # The same words in another body are not the same ordinance.
    assert history.match(second, "council", first, "pc") is None


def test_history_links_plat_to_ordinance_by_address():
    found = history.match(
        _keys(DAMASCUS_ORD + " Third and Final Reading"),
        "council",
        _keys(DAMASCUS_PLAT, cases=["ISUB-0226-000725"]),
        "pc",
    )
    assert found == {"kind": "address", "value": "118-120 Damascus Road"}


def test_history_links_case_numbers_and_vendors():
    a = _keys("Rezoning", cases=["ZONE-0126- 000711"])
    b = _keys("Ordinance", cases=["ZONE-0126-000711"])
    assert history.match(a, "x", b, "y") == {"kind": "case_number", "value": "ZONE-0126-000711"}
    found = history.match(
        _keys(FLOOD.format("2026-27")), "rsd", _keys(FLOOD.format("2025-2026")), "rsd"
    )
    assert found == {"kind": "vendor", "value": "Mark V. Williamson Co"}


def test_history_ignores_addresses_outside_the_title():
    loc = {"address": "1801 South Knoxville Avenue"}
    keys = _keys(MAIN_STREET, location=loc, text=MAIN_STREET + " 1801 South Knoxville Avenue")
    assert keys.address is None
    assert history.address_key("400 Block of Chesty Puller DR") == history.address_key(
        "400 Block of Chesty Puller Drive"
    )


# ---------------------------------------------------------------------------
# Freshness
# ---------------------------------------------------------------------------

# Real pairs from the City Council's AgendaCenter: meeting date and the
# CreationDate inside its minutes PDF (read with pdfinfo on 2026-10-18).
COUNCIL_MINUTES_FILE_DATES = [
    (date(2026, 8, 20), datetime(2026, 9, 18, 0, 7, 15, tzinfo=UTC)),
    (date(2026, 7, 16), datetime(2026, 8, 21, 1, 18, 13, tzinfo=UTC)),
    (date(2026, 6, 25), datetime(2026, 7, 18, 22, 38, 59, tzinfo=UTC)),
    (date(2026, 5, 21), datetime(2026, 7, 5, 21, 41, 22, tzinfo=UTC)),
]
FIRST_CHECK = datetime(2026, 10, 16, 16, 12, 23, tzinfo=UTC)


def _src(created_at, file_created_at=None, published_at=None):
    return SimpleNamespace(
        created_at=created_at, file_created_at=file_created_at, published_at=published_at
    )


def test_pdf_created_at_reads_metadata():
    from pypdf import PdfWriter

    w = PdfWriter()
    w.add_blank_page(width=72, height=72)
    # The 2026-08-20 council minutes carry this CreationDate.
    w.add_metadata({"/CreationDate": "D:20260917190715-05'00'"})
    buf = io.BytesIO()
    w.write(buf)
    assert pdf_created_at(buf.getvalue()) == datetime(2026, 9, 18, 0, 7, 15, tzinfo=UTC)
    assert pdf_created_at(b"not a pdf") is None


def test_minutes_lag_from_file_dates_is_a_floor():
    samples = []
    for meeting, created in COUNCIL_MINUTES_FILE_DATES:
        # All found on the first pass, so none count as first_seen.
        samples += freshness.minutes_samples(
            meeting, _src(FIRST_CHECK, created), _src(FIRST_CHECK), FIRST_CHECK
        )
    assert {s.basis for s in samples} == {"file_date"}
    assert sorted(s.days for s in samples) == [23, 28, 35, 45]
    lag = freshness.summarize("minutes", samples)
    assert lag == {
        "median_days": 28,
        "samples": 4,
        "basis": "file_date",
        "text": "Minutes usually take at least 4 weeks to post after a meeting.",
    }


def test_minutes_first_seen_needs_an_earlier_look_at_the_meeting():
    meeting = date(2026, 9, 17)
    later = FIRST_CHECK + timedelta(days=2)
    agenda_then = _src(FIRST_CHECK)
    # Agenda seen on the first pass, minutes appeared two days later: counts.
    got = freshness.minutes_samples(meeting, _src(later), agenda_then, FIRST_CHECK)
    assert [(s.basis, s.days) for s in got] == [("first_seen", 31)]
    # Agenda and minutes both first seen in the same later run: an old meeting
    # we just discovered, so no first_seen sample.
    assert freshness.minutes_samples(meeting, _src(later), _src(later), FIRST_CHECK) == []


def test_lag_needs_three_samples_and_prefers_first_seen():
    few = [freshness.Sample(date(2026, 8, 20), 28, "file_date")] * 2
    assert freshness.summarize("minutes", few) is None
    seen = [freshness.Sample(date(2026, 8, d), 30 + d, "first_seen") for d in (1, 2, 3)]
    lag = freshness.summarize("minutes", [*few, few[0], *seen])
    assert lag["basis"] == "first_seen"
    assert lag["median_days"] == 32
    assert lag["text"] == "Minutes usually post about 4 weeks after a meeting."


def test_agenda_lead_text():
    assert freshness.lag_text("agenda", 6, "posted_date") == (
        "Agendas usually post about 6 days before a meeting."
    )
    assert freshness.lag_text("agenda", 0, "first_seen") == (
        "Agendas usually post the day of a meeting."
    )


def test_check_note_is_plain():
    req = httpx.Request("GET", "https://www.popecountyar.gov/calendar-view?id=101")
    resp = httpx.Response(403, request=req)
    err = httpx.HTTPStatusError("forbidden", request=req, response=resp)
    assert ingest.check_note(err) == "www.popecountyar.gov answered with an error (HTTP 403)."
    assert ingest.check_note(ValueError("x")) == "The check stopped on an unexpected error."


def test_stable_html_ignores_boardbook_token():
    import re

    from legtrack_platform.docket.store import stable_html

    page = gzip.decompress((FIX / "boardbook_agenda_750937.html.gz").read_bytes())
    token = re.search(rb'name="__RequestVerificationToken" type="hidden" value="([^"]+)"', page)
    assert token
    # A second fetch of a BoardBook agenda differs only in this token.
    other = page.replace(
        token.group(1), b"CfDJ8Fdzrs7xxJRCuos7D8CY88x5W0eyYpTye-lXIatSDaWRHoWKj0RJ"
    )
    assert other != page
    assert stable_html(other) == stable_html(page)
    assert b"Russellville" in stable_html(page)


# ---------------------------------------------------------------------------
# What it means for you
# ---------------------------------------------------------------------------

# City of Ozark, Arkansas, water department rates page, retrieved 2026-10-18
# (https://cityofozarkwater.com/rates-and-policies).
OZARK_SANITATION = (
    "Per City Ordinance ALL residential customers within the City Limits will be charged"
    " $14.11 per month for sanitation pick up."
)


def test_for_you_quotes_a_per_household_figure():
    assert for_you.find(OZARK_SANITATION) == OZARK_SANITATION
    got = for_you.for_you([(None, "a"), (f"Rates. {OZARK_SANITATION} Other text.", "b")])
    assert got == {"text": OZARK_SANITATION, "source_id": "b"}


def test_for_you_ignores_money_not_tied_to_a_home():
    for real in (
        # Russellville sources in the pilot DB.
        "Consideration of a Resolution Levying Millage Taxes on all Property in the City of"
        " Russellville, Arkansas, for the Year 2026, Repealing Resolution No. 2374 and for"
        " Other Purposes.",
        "from the Boys and Girls Club for the 4th Quarter of 2025 in the amount of"
        " $33,580.65. Sponsored by the Boys and Girls Club.",
        "staff does not believe this once a month distribution will have much of an impact"
        " on traffic patterns for the area.",
        "Discussion regarding CARDS CPI Rate Increase The Finance Committee moved to Full"
        " Council with no recommendation.",
    ):
        assert for_you.find(real) is None
    # No source id, no line.
    assert for_you.for_you([(OZARK_SANITATION, None)]) is None


# ---------------------------------------------------------------------------
# Meeting video (docket/video.py). Text from the Russellville City Council
# meeting of September 17, 2026 (YouTube ocSG4U0Q2Bw), transcribed by whisper.cpp.
# ---------------------------------------------------------------------------

COUNCIL_0917 = (
    "Item one is going to be a consideration of an ordinance approving the private club "
    "permit for Backwoods Hangout LLC as required for the state private club permit "
    "application for the Arkansas Alcoholic Beverage Control Division per Arkansas Code, "
    "annotated 3-9-22. This will be the second final reading. Mayor, I move we suspend the "
    "rules, dispense with the reading requirement, read by title only with short "
    "explanation for the second and final reading. I've got a motion and a second to "
    "suspend the rules, read by title only with a short explanation. All in favor? Aye. "
    "Any opposed?"
)


def test_whisper_segments_drop_silence_phrases():
    from legtrack_platform.docket import video

    data = json.loads((FIX / "whisper_council_2026-09-17.json").read_text())
    segs = video.segments_from_whisper(data)
    # The four 30-second "Thank you." windows are the pre-roll before the meeting.
    assert segs[0]["text"] == "September 17, 2026, full council."
    assert segs[0] == {"idx": 0, "start_ms": 119980, "end_ms": 122300, "text": segs[0]["text"]}
    assert "Thank you." not in [s["text"] for s in segs]
    assert [s["idx"] for s in segs] == list(range(len(segs)))
    assert len(segs) == 6


def test_recap_claims_need_real_quotes():
    from legtrack_platform.docket import video

    ok = {
        "claims": [
            {
                "claim": "The council took up a private club permit for Backwoods Hangout LLC.",
                "quote": "an ordinance approving the private club permit for Backwoods Hangout LLC",
            }
        ],
        "errors": [],
    }
    assert video.check_claims(ok, COUNCIL_0917) == []
    # Case and punctuation do not matter; the words do.
    loose = {"claims": [{"claim": "x", "quote": "ALL IN FAVOR?  aye"}], "errors": []}
    assert video.check_claims(loose, COUNCIL_0917) == []
    made_up = {"claims": [{"claim": "x", "quote": "the motion carries"}], "errors": []}
    assert video.check_claims(made_up, COUNCIL_0917) == ["quote not in transcript: x"]
    assert video.check_claims({"claims": [{"claim": "x", "quote": None}], "errors": []}, "") == [
        "no supporting quote: x"
    ]
    assert video.check_claims({"claims": [], "errors": []}, COUNCIL_0917)
    flagged = {**ok, "errors": ["says passed; only read"]}
    assert video.check_claims(flagged, COUNCIL_0917) == ["verifier: says passed; only read"]


def test_recap_fact_check_allows_decisions_not_new_numbers():
    ctx = "Russellville City Council September 17, 2026"
    good = "The Russellville City Council took up a private club permit for Backwoods Hangout LLC."
    assert summarize.problems(good, COUNCIL_0917, ctx, decisions=True) == []
    decided = "The permit was approved."
    assert summarize.problems(decided, COUNCIL_0917, ctx) == ["decision was approved"]
    assert summarize.problems(decided, COUNCIL_0917, ctx, decisions=True) == []
    bad = "The council approved it 6-0 for Main Street Grill."
    found = summarize.problems(bad, COUNCIL_0917, ctx, decisions=True)
    assert "number 6" in found and "name Main" in found


def test_reingest_keeps_video_transcript():
    src = __import__("uuid").uuid4()
    old = {
        "video_id": "ocSG4U0Q2Bw",
        "transcript_status": "transcribed",
        "recap": {"text": "r", "label": "From the meeting video", "generated_at": "t"},
        "pipeline": {"hearing_id": "h"},
    }
    new = {
        "video_id": "ocSG4U0Q2Bw",
        "transcript_status": "none",
        "recap": None,
        "title_as_posted": "T",
    }
    video, sid = ingest.keep_transcript(old, (new, src))
    assert sid == src and video["transcript_status"] == "transcribed"
    assert video["recap"] == old["recap"] and video["pipeline"] == {"hearing_id": "h"}
    assert video["title_as_posted"] == "T"
    # A different video starts fresh.
    other, _ = ingest.keep_transcript(old, ({**new, "video_id": "hBBbD6r3_Po"}, src))
    assert other["transcript_status"] == "none" and "pipeline" not in other


def test_fetch_retries_then_gives_up_politely(monkeypatch):
    import asyncio

    import httpx

    from legtrack_platform.docket import store

    waits: list[float] = []

    async def no_wait(s):
        waits.append(s)

    monkeypatch.setattr(store, "_sleep", no_wait)
    answers = iter([503, 429, 200])

    def handler(request):
        code = next(answers)
        headers = {"retry-after": "30"} if code == 429 else {}
        return httpx.Response(code, headers=headers, content=b"ok")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await store.fetch(c, "https://example.test/agenda.pdf")

    assert asyncio.run(go())[0] == b"ok"
    assert waits == [2.0, 30.0]

    # A 404 is an answer, not a failure: no retry.
    calls = []

    def missing(request):
        calls.append(1)
        return httpx.Response(404)

    async def go404():
        async with httpx.AsyncClient(transport=httpx.MockTransport(missing)) as c:
            return await store.get_with_retry(c, "https://example.test/x")

    assert asyncio.run(go404()).status_code == 404 and len(calls) == 1

    # Network errors retry, then raise the last one.
    def refused(request):
        raise httpx.ConnectError("refused", request=request)

    async def go_refused():
        async with httpx.AsyncClient(transport=httpx.MockTransport(refused)) as c:
            return await store.get_with_retry(c, "https://example.test/x")

    waits.clear()
    try:
        asyncio.run(go_refused())
        raise AssertionError("expected ConnectError")
    except httpx.ConnectError:
        pass
    assert waits == [2.0, 4.0]


def test_stable_html_ignores_boardbook_attachment_flicker():
    from legtrack_platform.docket.collectors import boardbook
    from legtrack_platform.docket.store import stable_html

    # Two fetches of the same agenda minutes apart on 2026-10-18 (saved after
    # stable_html as it was then): one lists item 18183537's three bid files,
    # the other leaves them out.
    a = gzip.decompress((FIX / "boardbook_agenda_745374_with_attachments.html.gz").read_bytes())
    b = gzip.decompress((FIX / "boardbook_agenda_745374_attachments_missing.html.gz").read_bytes())
    assert b"Russellville Junior High Reroof - Bid Tab" in a
    assert b"Russellville Junior High Reroof - Bid Tab" not in b
    assert stable_html(a) == stable_html(b)
    items_a = boardbook.parse_agenda_page(a.decode()).items
    assert items_a and items_a == boardbook.parse_agenda_page(stable_html(a).decode()).items


def test_plain_text_is_frozen_until_the_posted_text_changes():
    from legtrack_platform.docket import summarize
    from legtrack_platform.docket.ingest import needs_rewrite
    from legtrack_platform.docket.models import LocalAgendaItem

    # Council item 454626d9 (Aug 2026 agenda), whose AI title a re-run once
    # replaced with the bare posted title "Appropriation".
    title = "Appropriation"
    text = (
        "Appropriation Appropriated from the Parks & Rec One Cent Sales Tax Fund (08)"
        " Reserves the sum of $85,288.63 to be used for the following purposes:"
    )
    r = LocalAgendaItem(
        title_as_posted=title,
        text_as_posted=text,
        plain_title="Spend $85,288.63 on the Illinois Bayou Park boat dock",
        plain_method="ai_from_source",
        plain_input_sha="sha-from-an-older-prompt",
        plain_source_sha=summarize.source_sha(title, text),
    )
    # A new model or prompt alone does not trigger a rewrite.
    assert not needs_rewrite(r)
    # A changed posted text does.
    r.text_as_posted = text + " To fund the Replacement of the Illinois Bayou Park Boat Dock."
    assert needs_rewrite(r)
    # A failed attempt (empty sha) is retried.
    r.text_as_posted, r.plain_input_sha, r.plain_method = text, "", "as_posted"
    assert needs_rewrite(r)


def test_rewrites_do_not_repeat_the_reality_for_realty_typo():
    from legtrack_platform.docket import summarize
    from legtrack_platform.docket.ingest import needs_rewrite
    from legtrack_platform.docket.models import LocalAgendaItem

    # Council Aug 20, 2026, item 33b894c2: the posted title says "Reality".
    title = (
        "Consideration of an Ordinance Rezoning Certain Reality in the city of Russellville,"
        " Arkansas and for Other Purposes. Submitted by Susan Heinzen."
    )
    src = summarize.source_text(title, None)
    assert "Rezoning Certain Realty" in src and "Reality" not in src
    assert summarize.problems("Ordinance rezoning certain reality", src) == [
        "source typo certain reality"
    ]
    assert summarize.problems("Ordinance rezoning certain realty", src) == []
    r = LocalAgendaItem(
        title_as_posted=title,
        text_as_posted=None,
        plain_title="Ordinance rezoning certain reality",
        plain_method="ai_from_source",
        plain_input_sha="sha",
        plain_source_sha=summarize.source_sha(title, None),
    )
    assert needs_rewrite(r)
    # Spelled right but vague: it drops the applicant, the only thing that tells
    # this rezoning from the others.
    r.plain_title = "Ordinance rezoning certain realty"
    assert needs_rewrite(r)
    r.plain_title = "Rezone land for Susan Heinzen"
    assert not needs_rewrite(r)


def test_repeated_sentence_in_a_posted_title_is_shown_once():
    from legtrack_platform.docket.parsing import drop_repeated_sentences

    # Council Aug 20, 2026, item 7, exactly as posted.
    posted = (
        "Consideration of an Ordinance Amending the Current Zoning Code for the City of"
        " Russellville, Arkansas, Adopted by Ordinance No. 2443 and for Other Purposes."
        " Submitted by the City of Russellville. Submitted by the City of Russellville."
    )
    assert drop_repeated_sentences(posted) == posted.removesuffix(
        " Submitted by the City of Russellville."
    )
    assert drop_repeated_sentences("Approve minutes.") == "Approve minutes."


def test_pc_tabled_item_is_not_labeled_denied():
    # PC May 7, 2026: a motion to deny died for lack of a second, then a motion
    # to table passed unanimously. The item was tabled, not denied.
    _, _, blocks = civicplus.parse_pc_minutes(_text("pc_minutes_2026-05-07.txt"))
    tabled = [
        b
        for b in blocks
        if b.outcome and "motion to table the application" in (b.outcome.as_written or "")
    ]
    assert tabled
    assert tabled[0].outcome.status == "tabled"
    assert tabled[0].outcome.label.startswith("Tabled")


def test_board_outcome_classes_follow_the_motion_verb():
    # RSD Mar 10, 2026: "To table Deputy Superintendent Contract ... Carried. Yea: 6, Nay: 0"
    m = boardbook.parse_board_minutes(_text("boardbook_minutes_2026-03-10.txt"))
    tabled = [x.outcome for x in m.motions if x.outcome.as_written.startswith("To table Deputy")]
    assert [(o.status, o.label) for o in tabled] == [("tabled", "Tabled, 6-0")]

    # RSD May 13, 2025: "the cost for continuing Fueling Brains" is an approval,
    # not a continuance.
    m = boardbook.parse_board_minutes(_text("boardbook_minutes_2025-05-13.txt"))
    fb = [x.outcome for x in m.motions if "continuing Fueling Brains" in x.outcome.as_written]
    assert [(o.status, o.label) for o in fb] == [("passed", "Passed 7-0")]

    # RSD Jun 9, 2026: pulling items decides nothing; the follow-up motion
    # approves the pulled items and sets 6.19 aside until later in the meeting.
    m = boardbook.parse_board_minutes(_text("boardbook_minutes_2026-06-09.txt"))
    pull = [x for x in m.motions if x.outcome.as_written.startswith("To pull items")]
    assert pull and pull[0].outcome.status == "see_source"
    combo = [x for x in m.motions if x.outcome.as_written.startswith("To approve pulled items")]
    by_status = {x.outcome.status: x.applies_to for x in combo}
    assert "6.19" not in by_status["passed"]
    assert {"6.5", "6.14", "6.16"} <= set(by_status["passed"])
    assert by_status["see_source"] == ["6.19"]


def test_procedural_roll_calls_are_not_positions_on_the_item():
    # RSD Jun 9, 2026: every member voted Yea to pull 6.20 (Special Services
    # Building upgrades) for discussion. That is not a vote on the upgrades.
    m = boardbook.parse_board_minutes(_text("boardbook_minutes_2026-06-09.txt"))
    pull = next(x.outcome for x in m.motions if x.outcome.as_written.startswith("To pull items"))
    assert (pull.roll, pull.yes, pull.no, pull.vote_kind) == (None, None, None, None)
    assert "Yea: 6, Nay: 0" in pull.as_written

    # RSD Mar 10, 2026: a carried motion to reject means the item failed, and a
    # Yea is a vote against it, so no names or counts are kept as positions.
    m = boardbook.parse_board_minutes(_text("boardbook_minutes_2026-03-10.txt"))
    rej = next(x.outcome for x in m.motions if x.outcome.as_written.startswith("To reject the PPC"))
    assert (rej.status, rej.label) == ("failed", "Rejected, 6-1 on a motion to reject")
    assert (rej.roll, rej.yes, rej.no) == (None, None, None)


def test_defer_outcome_classes():
    from legtrack_platform.docket.parsing import defer_outcome

    # Council minutes: a named later meeting is a postponement.
    assert defer_outcome(
        "Mr. Olson made a Motion to Table Finance Item 2 to the February 10, 2026 Agenda Prep Meeting.",
        True,
    ) == ("postponed", "Postponed")
    assert defer_outcome("Mr. Keller made a Motion to Table Finance Item 15.", True) == (
        "tabled",
        "Tabled",
    )
    assert defer_outcome("To approve the cost for continuing Fueling Brains System", True) is None
    assert defer_outcome("Move to approve tabling item 6.6", True) == ("tabled", "Tabled")
    assert defer_outcome("Move to table Personnel item 5.1.", False) == (
        "see_source",
        "Motion to table failed (see minutes)",
    )


def test_reading_labels_use_one_consistent_form():
    assert civicplus._reading_label("Second of Three Reading") == "second of three readings"
    assert civicplus._reading_label("First of Two Readings") == "first of two readings"
    assert civicplus._reading_label("Third and Final Reading") == "third and final reading"


def test_reading_motions_in_2025_council_minutes_are_not_passage():
    # Wording from the March 20, 2025 and January 23, 2025 council minutes.
    oc = civicplus._minutes_outcome(
        "Mr. Keller made a Motion to Approve New Business Item 1, to Suspend the Rules, "
        "Dispense with Reading Requirements, Read by Title Only, by Short Explanation and "
        "Read the Frist of Three Readings. Seconded by Mr. Gray. Motion Passed. Voice Vote 7-0.",
        None,
    )
    assert (oc.status, oc.label) == ("see_source", "Read for the first of three readings, 7-0")
    # The adoption motion's result was lost at a page break, so the reading's
    # tally must not be reported as the adoption.
    oc = civicplus._minutes_outcome(
        "Mr. Keller made a Motion to Approve Old Business Item 5, to Suspend the Rules, "
        "Dispense with Reading Requirements, Read by Title Only, by Short Explanation and "
        "Read the Second and Final Reading. Seconded by Mr. George. Motion Passed. Voice Vote "
        "7-0. Mr. Gray made a Motion to Adopt Old Business Item 5. Seconded by Mr. Keller. Motion",
        None,
    )
    assert (oc.status, oc.label) == ("see_source", "Read for the second and final reading, 7-0")


def test_council_minutes_skip_another_items_motion():
    # May 21, 2026 minutes as stored (OCR text): New Business Item 2's own
    # motions end "Roll Vote 7-0", then the clerk printed "Motion to Adopt
    # Unfinanced Business Item 1 ... Roll Vote 6-0" under it. That tally is not
    # Item 2's.
    lines = [
        Line(page=1, top=i * 10, bottom=i * 10 + 8, words=[Word(s, 0, i * 10, 100, 8, 99.0)])
        for i, s in enumerate(_gz("council_minutes_2026-05-21_ocr.txt.gz").splitlines())
        if s.strip()
    ]
    blocks = civicplus.parse_council_minutes(lines, {})
    nb2 = [b for b in blocks if (b.section, b.number) == ("New Business", "2")]
    adopt = next(b for b in nb2 if "Ordinance No. 2559" in b.title).outcome
    assert (adopt.status, adopt.yes, adopt.no) == ("passed", 7, 0)
    assert adopt.label == "Passed 7-0"
    assert "Unfinanced" not in adopt.as_written
    # A motion counts unless both its section and its number differ from the item's.
    text = (
        "Mr. Keller made a Motion to Table Finance Item 15. Seconded by Mr. George. "
        "Motion Passed. Voice Vote 7-0."
    )
    oc = civicplus._minutes_outcome(text, None, "Finance Committee", "15")
    assert (oc.status, oc.label) == ("tabled", "Tabled, 7-0")
    # Same section, other number: clerks misnumber sub-items, so it still counts.
    oc = civicplus._minutes_outcome(text, None, "Finance Committee", "14")
    assert (oc.status, oc.label) == ("tabled", "Tabled, 7-0")
    # July 16, 2026: New Business Item 1's only motion reads "Approve Old Business
    # Item 2". With no motion of its own, the item keeps it rather than show nothing.
    oc = civicplus._minutes_outcome(text, None, "New Business", "1")
    assert (oc.status, oc.label) == ("tabled", "Tabled, 7-0")


def test_agenda_center_past_year_fragment():
    # One POST to /AgendaCenter/UpdateCategoryList (year 2025, council) returns this.
    rows = civicplus.parse_agenda_center(
        _gz("agendacenter_council_2025.html.gz"), 8, "https://www.russellvillear.gov/AgendaCenter"
    )
    assert len(rows) == 15
    assert (rows[0].meeting_date, rows[-1].meeting_date) == (date(2025, 12, 18), date(2025, 1, 2))
    assert rows[0].file_key == "12182025-1126"
    assert all(r.minutes_url for r in rows)


# ---------------------------------------------------------------------------
# Plain titles keep what tells an item apart (critique round 3)
# ---------------------------------------------------------------------------

# Posted titles from the Russellville council agendas of Oct 15 and Aug 20, 2026.
REZONE_MAIN = (
    "Consideration of an Ordinance Rezoning Certain Realty in the city of Russellville, Arkansas"
    " and for Other Purposes. (2802 West Main Street, Russellville, Arkansas). Submitted by Carol"
    " Collins. Third and Final Reading"
)
REZONE_QT = (
    "Consideration of an Ordinance Rezoning Certain Realty in the City of Russellville, Arkansas"
    " and for Other Purposes. Submitted by QuikTrip Corporation on behalf of Amanda Nicholson."
)
REZONE_CASE = (
    "Ordinance Rezoning Certain Realty in the city of Russellville, Arkansas and for Other"
    " Purposes. Submitted by Joshua Spence (ZONE-0326-000742). Unanimously recommended denial by"
    " the Planning Commission."
)


def test_plain_titles_must_keep_the_address_case_or_applicant():
    assert summarize.specifics(REZONE_MAIN) == [("2802 West Main Street", ["2802", "Main"])]
    assert summarize.missing_specifics("Rezoning certain realty", REZONE_MAIN) == [
        "2802 West Main Street"
    ]
    assert summarize.missing_specifics("Rezone 2802 W Main St", REZONE_MAIN) == []
    # A person or place comes before a bare case number, which a resident can't read.
    assert summarize.specifics(REZONE_CASE) == [("Joshua Spence", ["Joshua", "Spence"])]
    assert "title uses a case number; name the place or applicant instead" in (
        summarize.title_rule_problems("Rezone ZONE-0326-000742 for Joshua Spence", REZONE_CASE)
    )
    assert summarize.title_rule_problems("Rezone land for Joshua Spence", REZONE_CASE) == []
    assert summarize.specifics("Rezoning request ZONE-0326-000742") == [
        ("ZONE-0326-000742", ["ZONE-0326-000742"])
    ]
    # The applicant is the one named after "on behalf of", not the filer.
    assert summarize.specifics(REZONE_QT) == [("Amanda Nicholson", ["Amanda", "Nicholson"])]
    assert summarize.missing_specifics("Rezone land for Amanda Nicholson", REZONE_QT) == []
    assert summarize.missing_specifics("Rezone land for QuikTrip Corporation", REZONE_QT) == [
        "Amanda Nicholson"
    ]
    # Council Aug 20, 2026, item 5: two applicants, both kept.
    two = (
        "Consideration of an Ordinance Rezoning Certain Reality in the city of Russellville,"
        " Arkansas and for Other Purposes. Submitted by Barrett & Associates on behalf of Jannie"
        " and Laura Lee Morris-Walker."
    )
    assert summarize.specifics(two) == [
        ("Jannie and Laura Lee Morris-Walker", ["Jannie", "Morris-Walker"])
    ]
    assert summarize.missing_specifics("Rezone land for Jannie", two) == [
        "Jannie and Laura Lee Morris-Walker"
    ]
    assert summarize.refers_to_item("Public hearing on item 1a")
    assert summarize.refers_to_item("Hear items 15.a and 16")
    assert not summarize.refers_to_item("Buy two items for the pool")
    # A submitter is only required on land items, and never "the City".
    assert summarize.specifics(ZONING) == []
    assert (
        summarize.specifics(
            "Consideration of a Resolution Authorizing the Donation of Surplus Personal Property"
            " to the Arkansas Tech University Police Department. Submitted by Chief David Ewing"
        )
        == []
    )
    assert summarize.title_key("Rezone 2802 West Main Street.") == summarize.title_key(
        "rezone 2802 west main street"
    )


@pytest.mark.asyncio
async def test_rewrite_retries_once_with_the_reasons_and_rejects_repeats():
    vague = json.dumps({"title": "Rezoning certain realty", "summary": None})
    good = json.dumps({"title": "Rezone 2802 West Main Street", "summary": None})
    client, calls = _openrouter([vague, good, '{"errors": []}'])
    p = await summarize.rewrite(
        client,
        api_key="t",
        model="writer",
        kind="action",
        title=REZONE_MAIN,
        text=None,
        body_name=COUNCIL,
        verify_model="checker",
    )
    assert (p.method, p.title, calls) == (
        "ai_from_source",
        "Rezone 2802 West Main Street",
        ["writer", "writer", "checker"],
    )
    # A title another item at the meeting already has is not used.
    client, _ = _openrouter([good, good, '{"title": "Rezone 2802 West Main Street"}'])
    p = await summarize.rewrite(
        client,
        api_key="t",
        model="writer",
        kind="action",
        title=REZONE_MAIN,
        text=None,
        body_name=COUNCIL,
        verify_model="",
        avoid=frozenset({"Rezone 2802 West Main Street"}),
    )
    assert p.method == "as_posted"
    # A legal opener is sent back.
    approve = json.dumps({"title": "Approve rezoning 2802 West Main Street", "summary": None})
    client, calls = _openrouter([approve, good])
    p = await summarize.rewrite(
        client,
        api_key="t",
        model="writer",
        kind="action",
        title=REZONE_MAIN,
        text=None,
        body_name=COUNCIL,
        verify_model="",
    )
    assert (p.title, calls) == ("Rezone 2802 West Main Street", ["writer", "writer"])


def test_bare_public_hearing_is_named_after_the_item_posted_under_it():
    from legtrack_platform.docket.ingest import name_public_hearings
    from legtrack_platform.docket.models import LocalAgendaItem

    mid = uuid.uuid4()

    def item(ordinal, number, kind, title, plain=None):
        return (
            LocalAgendaItem(
                meeting_id=mid,
                ordinal=ordinal,
                number=number,
                kind=kind,
                title_as_posted=title,
                plain_title=plain,
                plain_method="ai_from_source" if plain else "as_posted",
            ),
            None,
        )

    # Council Oct 15, 2026, New Business 1, 1a and 2.
    rows = [
        item(26, "1", "public_hearing", "Public Hearing"),
        item(
            27,
            "1a",
            "action",
            "Consideration of an Ordinance Vacating and Abandoning Twenty"
            " Foot (20') Wide Alley ...",
            "Close an alley in the J.L. Shinn Addition",
        ),
        item(28, "2", "public_hearing", "Public Hearing"),
        # Mar 19, 2026, New Business 1 and 1a, where 1a kept its long posted title.
        item(40, "1", "public_hearing", "Public Hearing"),
        item(
            41,
            "1a",
            "action",
            "Consideration of an Ordinance Vacating of Approximately One Hundred and Twenty Feet"
            " (120') Portion of Twelve Foot (12') Wide Alley between Lots 1-3 and 10-12 of Block 8"
            " of the Madison White Addition.",
        ),
    ]
    name_public_hearings(rows)
    assert rows[0][0].plain_title == "Public hearing: Close an alley in the J.L. Shinn Addition"
    # Written by a rule, not posted and not by a model.
    assert rows[0][0].plain_method == "derived"
    assert rows[3][0].plain_method == "as_posted"
    assert rows[2][0].plain_title == "Public hearing (the agenda does not say on what)"
    # Never "Public hearing on item 1a": a matter too long to name keeps the posted title.
    assert rows[3][0].plain_title == "Public Hearing"
    assert rows[1][0].plain_title == "Close an alley in the J.L. Shinn Addition"


def test_no_report_is_named_after_its_section():
    from legtrack_platform.docket.ingest import name_no_reports
    from legtrack_platform.docket.models import LocalAgendaItem

    mid = uuid.uuid4()
    # Council Apr 16, 2026: Mayor's Report 1 and Personnel Committee 1.
    rows = [
        (
            LocalAgendaItem(
                meeting_id=mid,
                ordinal=n,
                number="1",
                kind=kind,
                section=section,
                title_as_posted="No Report",
                plain_method="as_posted",
            ),
            None,
        )
        for n, kind, section in [
            (3, "info", "Mayor's Report"),
            (9, "action", "Personnel Committee"),
        ]
    ]
    name_no_reports(rows)
    assert [r.plain_title for r, _ in rows] == [
        "Mayor's Report: no report",
        "Personnel Committee: no report",
    ]
    assert all(r.title_as_posted == "No Report" for r, _ in rows)


def test_one_opening_per_kind_of_item():
    # Council Aug 20, 2026: two private club permits on the same night.
    heartland = (
        "Consideration of an Ordinance Approving the Private Club Permit for Heartland Pizza"
    )
    assert summarize.type_opening(heartland) == "Approve a private club permit for"
    assert (
        summarize.title_rule_problems(
            "Approve a private club permit for Heartland Pizza", heartland
        )
        == []
    )
    assert summarize.title_rule_problems("Set a private club permit for Heartland Pizza", heartland)
    assert summarize.type_opening(REZONE_MAIN) == "Rezone"
    assert summarize.type_opening("Boys & Girls Club reimbursement") is None


def test_posted_titles_are_tidied_by_fixed_rules():
    t = summarize.tidy_posted
    # School Board, Oct 2026, and council Oct 15, 2026, as posted.
    assert t("Consider approving Resolution with Luke Duffield.", "action") == (
        "Approve Resolution with Luke Duffield"
    )
    assert (
        t(
            "Consideration of the reimbursement request from Boys & Girls Club for Third Quarter"
            " 2026 in the amount of $19,596.79.",
            "action",
            ("$19,596.79",),
        )
        == "Consider the reimbursement request from Boys & Girls Club for Third Quarter 2026"
    )
    # The amount stays when the item's money does not show it (a typo the parser skipped).
    assert t("Reimbursement in the amount of $50.000.00.", "action") == (
        "Reimbursement in the amount of $50.000.00"
    )
    assert (
        t(
            "Consideration of an Ordinance Vacating and Abandoning Twenty Foot (20') Wide Alley",
            "action",
        )
        == "Vacate and abandon Twenty Foot (20') Wide Alley"
    )
    assert t("Consideration of a Resolution for Approval of the 2026 Rules", "action") == (
        "Approve the 2026 Rules"
    )
    assert t("Review and Consideration of July 2026 Financials", "info") == (
        "Review July 2026 Financials"
    )
    assert t("Appointment of Board Member Selection Committee", "action") == (
        "Appoint Board Member Selection Committee"
    )
    assert t("Facilities Report", "info") == "Hear the Facilities Report"
    assert t("SCHOOL BOARD POLICY", "info") == "School board policy"
    assert t("RSD Staff Excellence", "info") == "RSD Staff Excellence"


def test_boardbook_attendance_is_the_roll_not_the_roll_calls():
    # RSD Sep 15, 2026: "Present: 6, Absent: 1". Roll call lines also start with
    # "Name: Absent" ("Tyler Loop: Absent, Jason Cunningham: Yea, ..."); they
    # once doubled Loop and Cunningham, and OCR's "Jeff Terry: , Present"
    # dropped Terry.
    m = boardbook.parse_board_minutes(_text("boardbook_minutes_2026-09-15.txt"))
    assert m.attendance == [
        ("Jason Cunningham", "present"),
        ("Luke Duffield", "present"),
        ("Donna Hindsman", "present"),
        ("Don Jacimore", "present"),
        ("Tyler Loop", "absent"),
        ("Jeff Terry", "present"),
        ("Janet Winn", "present"),
    ]
    stray = "Don Jacimore: Present \u2018\nGeorganne Rollans: Present (Virtual)\nTyler Loop: Present ' .\n"
    assert boardbook.parse_board_minutes(stray).attendance == [
        ("Don Jacimore", "present"),
        ("Georganne Rollans", "present"),
        ("Tyler Loop", "present"),
    ]
