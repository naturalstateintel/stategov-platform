"""Wave 109-A: four data-trust fixes.

1. Arkansas Code citations: the page's margin line number is not part of a
   citation (2027R HB1022, page 4, line 22: "§ 26-26-" + margin 22 + "1110;").
2. A bill its author withdrew is dead until an action revives it.
3. The official Acts register marks a bill enacted when the action feed did
   not (2025R HB1071 = Act 159, HB1158 = Act 226).
4. A hidden or dismissed bill comes back when a new amendment is filed on it.
"""

from __future__ import annotations

import json
import random
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform import acts_register, bill_outcome, hidden_bill_resurface
from legtrack_platform.acalink.parser import _denoise
from legtrack_platform.acts_register import (
    ACTS_CONFLICT_RULE,
    ACTS_RULE,
    RegisterAct,
    approval_date,
    normalize_bill_number,
    parse_register_page,
)
from legtrack_platform.code_citations import parse_code_citations
from legtrack_platform.config import get_settings
from legtrack_platform.scripts import reclassify_withdrawn, reextract_code_citations
from legtrack_platform.workers import alert_events, sos_acts_reconciler
from legtrack_platform.workers.arkleg_ingester import (
    _refresh_bill_disposition,
    _refresh_bill_status,
)
from legtrack_platform.workers.ms_legiscan_dataset import derive_ms_disposition
from legtrack_platform.workers.sos_acts_reconciler import BillState, plan_reconciliation
from tests.conftest import TEST_DB_URL

FIXTURES = Path(__file__).parent / "fixtures"
HB1022 = (FIXTURES / "w109_hb1022_2027R.txt").read_text()


def cites(source: str) -> dict[str, str]:
    return {c.citation: c.action_verb for c in parse_code_citations(source)}


# ---------------------------------------------------------------------------
# 1. Citations: margin line numbers, page furniture, operative verbs
# ---------------------------------------------------------------------------


def test_hb1022_margin_line_number_is_not_a_statute():
    """The bill as pypdf extracts it. Line 22 of page 4 ends "§ 26-26-" and the
    margin number lands on the hyphen: "§ 26-26-22", then "1110; or"."""
    assert "under § 26-26-22 \n1110; or 23 \n" in HB1022
    found = cites(HB1022)
    assert "26-26-22" not in found
    assert found["26-26-1110"] == "references"
    assert found == {
        "Title 26, Chapter 3": "adds",
        "26-3-312": "references",
        "26-26-407": "references",
        "26-26-1110": "references",
        "26-26-1118": "references",
        "26-26-1124": "amends",
        "26-27-317": "amends",
    }


def test_hb1022_amends_the_enacting_target_and_only_references_unchanged_text():
    """SECTION 4 amends § 26-27-317(a)(3). § 26-26-407 and § 26-26-1110 sit in
    the unchanged statutory text it reprints."""
    found = cites(HB1022)
    assert found["26-27-317"] == "amends"
    assert found["26-26-407"] == "references"
    assert found["26-26-1110"] == "references"


def test_hb1022_citation_split_by_a_page_break_survives():
    """Page 2 ends "authorized under §"; page 3 opens "26-26-1118." after the
    running header and the page-number stamp."""
    assert "under § 36 \n  HB1022 \n \n 3 12/09/2026 4:34:14 PM AHF080 \n26-26-1118. 1 \n" in HB1022
    clean = _denoise(HB1022)
    assert "authorized under § 26-26-1118. (f)(1)" in clean
    assert "AHF080" not in clean and "4:34:14" not in clean


def test_denoise_rejoins_hyphen_wraps_and_drops_every_margin_number():
    clean = _denoise(HB1022)
    assert "under § 26-26-1110; or (D)" in clean
    assert "a property's tax-exempt status" in clean
    assert "tax-16" not in clean and "26-26-22" not in clean
    # "Sections 1-4 of this act" keeps its range; line 32 does not join it.
    assert "Sections 1-4 of this act are effective" in clean


@pytest.mark.parametrize(
    "source",
    [
        # The line number leads the wrapped line.
        "directions established by the division under § 26-26-\n22 1110; or",
        # The line number trails, glued to the hyphen (pypdf), with the
        # neighbouring lines' numbers either side.
        "(C)  Valuation of producing mineral rights in accordance 21 \n"
        "with the directions established by the division under § 26-26-22 \n"
        "1110; or 23 \n",
        # A space between the hyphen and the margin number.
        "rights in accordance 21 \nby the division under § 26-26- 22 \n1110; or 23 \n",
    ],
)
def test_wrapped_citation_never_takes_the_line_number(source):
    assert cites(source) == {"26-26-1110": "references"}


def test_margin_stripping_leaves_real_numbers_alone():
    # A section that really ends in 22, on line 5 of the page.
    numbered = "as provided 4 \nunder § 26-51-22 5 \nof this title. 6 \n"
    assert cites(numbered) == {"26-51-22": "references"}
    # No margin column: a list of sections, one a line, counts up by itself.
    assert cites("See § 6-17-201\nand § 6-17-202\nand § 6-17-203.") == {
        "6-17-201": "references",
        "6-17-202": "references",
        "6-17-203": "references",
    }
    assert cites("See § 6-17-21\nand § 6-17-22\nand § 6-17-23.") == {
        "6-17-21": "references",
        "6-17-22": "references",
        "6-17-23": "references",
    }
    # A chapter number wrapped onto its own line with no margin column.
    assert cites("Arkansas Code Title 26, Chapter\n51, is amended to add a section.") == {
        "Title 26, Chapter 51": "adds"
    }


def test_wrapped_chapter_number_does_not_take_the_margin_number():
    source = (
        "BE IT ENACTED BY THE GENERAL ASSEMBLY: 20 \n"
        " SECTION 1.  Arkansas Code Title 26, Chapter 21 \n"
        "51, Subchapter 2, is amended to add an additional section. 22 \n"
    )
    assert cites(source) == {"Title 26, Chapter 51": "adds"}


def test_enacting_clause_that_crosses_a_page_break_keeps_its_verb():
    """2027R SB2, SECTION 13: the clause opens on line 35 and ends on the next
    page. The page furniture between them used to cut the verb off."""
    source = (
        "satisfied. 33 \n 34 \n"
        " SECTION 13.  Arkansas Code § 23-4-1104(a)(2), concerning alternative 35 \n"
        "  SB2 \n \n 13 12/09/2026 4:34:14 PM ANS011 \n"
        "procedures for modifying rates and charges, is amended to read as follows: 1 \n"
        "  (2)  The rates and charges filed under § 23-4-2 \n"
        "1104 if: 3 \n"
    )
    assert cites(source) == {"23-4-1104": "amends"}


def test_only_the_enacting_clause_is_operative():
    source = (
        "SECTION 1. Arkansas Code § 26-27-317(a)(3), concerning applications for adjustment, "
        "is amended to read as follows: (3) The board shall not consider a petition for the "
        "valuation of land under § 26-26-407, which is repealed on that date; or "
        "SECTION 2. EFFECTIVE DATE. " + "This act takes effect as the law provides. " * 6
        + "Until then § 26-26-1110 is repealed in part."
    )
    assert cites(source) == {
        "26-26-407": "references",
        "26-26-1110": "references",
        "26-27-317": "amends",
    }


@asynccontextmanager
async def _scope():
    engine = create_async_engine(TEST_DB_URL, future=True)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
            await session.commit()
    finally:
        await engine.dispose()


# Drawn without replacement: some tests here commit their session, so a repeat
# would break the unique (jurisdiction, code) constraint.
_CODES = iter(random.sample(range(3001, 9999, 2), 500))


def _code() -> str:
    """A session code ArkLeg's pattern accepts and no other test uses."""
    return f"{next(_CODES)}R"


async def _session(db, code: str | None = None, jurisdiction: str = "AR") -> tuple[uuid.UUID, str]:
    sid, code = uuid.uuid4(), code or _code()
    await db.execute(
        text(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
            "VALUES (:id, :j, :code, 2025, 'regular', 'W109 test session')"
        ),
        {"id": sid, "j": jurisdiction, "code": code},
    )
    return sid, code


async def _bill(db, sid: uuid.UUID, measure: str, *, disposition: str = "pending") -> uuid.UUID:
    bid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, "
            "disposition) VALUES (:id, :sid, :m, :ch, 'B', :n, :t, :d)"
        ),
        {"id": bid, "sid": sid, "m": measure, "ch": measure[0], "n": int(measure[2:]),
         "t": f"An act concerning {measure}", "d": disposition},
    )
    return bid


async def _actions(db, bid: uuid.UUID, *rows: str | tuple[str, str], day: int = 0) -> None:
    """Actions a day apart, oldest first, from `day`. A (description, status)
    pair sets validation_status."""
    start = datetime(2025, 2, 1, 15, 0, tzinfo=UTC) + timedelta(days=day)
    for i, row in enumerate(rows):
        description, status = row if isinstance(row, tuple) else (row, "clean")
        await db.execute(
            text(
                "INSERT INTO bill_actions (id, bill_id, action_date, action_description, sequence, "
                "validation_status) VALUES (:id, :b, :d, :t, 0, :v)"
            ),
            {"id": uuid.uuid4(), "b": bid, "d": start + timedelta(days=i), "t": description,
             "v": status},
        )


async def _refresh(db, sid: uuid.UUID) -> None:
    await _refresh_bill_status(db, session_ids=[sid])
    await _refresh_bill_disposition(db, session_ids=[sid])


async def _disposition(db, bid: uuid.UUID) -> str:
    return await db.scalar(text("SELECT disposition FROM bills WHERE id = :id"), {"id": bid})


async def test_reextract_replaces_stale_citations_and_is_idempotent(db, monkeypatch):
    sid, code = await _session(db)
    bid = await _bill(db, sid, "HB1022")
    version = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO bill_versions (id, bill_id, version_label, pdf_url, source) VALUES "
            "(:id, :b, 'Filed', :u, 'arkleg_pdf_fallback')"
        ),
        {"id": version, "b": bid, "u": "https://example.org/hb1022-filed.pdf"},
    )
    await db.execute(
        text(
            "INSERT INTO bill_version_texts (bill_version_id, text_content, char_count, "
            "extract_status, source_url) VALUES (:v, :t, :n, 'ok', :u)"
        ),
        {"v": version, "t": HB1022, "n": len(HB1022), "u": "https://example.org/hb1022-filed.pdf"},
    )
    # What the extractor wrote before the fix.
    await db.execute(
        text(
            "INSERT INTO bill_code_citations (id, bill_id, bill_version_id, title, chapter, "
            "section, citation, action_verb) VALUES "
            "(gen_random_uuid(), :b, :v, '26', '26', '22', '26-26-22', 'references'), "
            "(gen_random_uuid(), :b, :v, '26', '27', '317', '26-27-317', 'amends')"
        ),
        {"b": bid, "v": version},
    )
    await db.commit()
    monkeypatch.setattr(reextract_code_citations, "session_scope", _scope)

    async def stored() -> dict[str, str]:
        async with _scope() as s:
            rows = await s.execute(
                text("SELECT citation, action_verb FROM bill_code_citations WHERE bill_version_id = :v"),
                {"v": version},
            )
            return dict(rows.all())

    dry = await reextract_code_citations.reextract(code, dry_run=True)
    assert dry["versions"] == 1 and dry["removed"] == 1 and dry["added"] >= 5
    assert await stored() == {"26-26-22": "references", "26-27-317": "amends"}

    real = await reextract_code_citations.reextract(code, bill="hb1022")
    assert (real["removed"], real["added"], real["retagged"]) == (dry["removed"], dry["added"], 0)
    after = await stored()
    assert "26-26-22" not in after and after == cites(HB1022)

    again = await reextract_code_citations.reextract(code)
    assert (again["versions"], again["added"], again["removed"], again["retagged"]) == (1, 0, 0, 0)
    assert await stored() == after


# ---------------------------------------------------------------------------
# 2. Withdrawn by author is dead
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "description",
    [
        "WITHDRAWN BY AUTHOR",
        "Withdrawn by Author",
        "withdrawn by the author",
        "Withdrawn by sponsor",
        "Bill withdrawn from further consideration",
    ],
)
def test_author_withdrawal_wordings(description):
    assert bill_outcome.is_author_withdrawal(description)


@pytest.mark.parametrize(
    "description",
    [
        "Withdrawn from Committee and placed on the calendar",
        "Withdrawn from Committee and placed on second reading for the purpose of amendment",
        "Amendment # 2 was withdrawn",
        "Objection Withdrawn",
        None,
    ],
)
def test_other_withdrawals_are_not_the_bill(description):
    assert not bill_outcome.is_author_withdrawal(description)


def test_outcome_is_never_open_for_a_withdrawn_bill():
    assert bill_outcome.outcome_of("withdrawn") == "dead"
    assert bill_outcome.outcome_of("pending") == "open"
    assert bill_outcome.outcome_of("enacted") == "law"
    assert {bill_outcome.outcome_of(d) for d in bill_outcome.DEAD_DISPOSITIONS} == {"dead"}
    assert "'withdrawn'" in bill_outcome.outcome_sql("b.disposition")


def test_withdrawal_holds_until_a_revival():
    filed = ["Filed", "Read the first time, rules suspended, read the second time"]
    gone = [*filed, "WITHDRAWN BY AUTHOR"]
    assert not bill_outcome.withdrawn_for_good(filed)
    assert bill_outcome.withdrawn_for_good(gone)
    assert bill_outcome.withdrawn_for_good([*gone, "Letter filed with the Chief Clerk"])
    assert not bill_outcome.withdrawn_for_good([*gone, "Re-referred to the Committee on Judiciary"])
    assert not bill_outcome.withdrawn_for_good([*gone, "Read the third time and passed"])
    assert not bill_outcome.withdrawn_for_good([*gone, "Amendment No. 1 read and adopted"])
    # Revived, then withdrawn again.
    assert bill_outcome.withdrawn_for_good([*gone, "Re-referred to Judiciary", "Withdrawn by author"])


def test_ms_withdrawal_is_not_pending():
    assert derive_ms_disposition(1, "Withdrawn by author", False) == "withdrawn"
    assert derive_ms_disposition(1, "Referred To Judiciary A", False) == "pending"
    assert derive_ms_disposition(4, "Withdrawn by author", False) == "enacted"


async def test_disposition_withdrawn_and_revived(db):
    sid, _ = await _session(db)
    filed = ("Filed", "Read the first time, rules suspended, read the second time and referred")
    cases = {
        "HB1": ((*filed, "WITHDRAWN BY AUTHOR"), "withdrawn"),
        "HB2": ((*filed, "Withdrawn by sponsor"), "withdrawn"),
        "HB3": ((*filed, "Bill withdrawn from further consideration"), "withdrawn"),
        # The leak: a row lands after the withdrawal and becomes the latest action.
        "HB4": ((*filed, "WITHDRAWN BY AUTHOR", "Letter filed with the Chief Clerk"), "withdrawn"),
        "HB5": ((*filed, "WITHDRAWN BY AUTHOR", "Re-referred to the Committee on JUDICIARY"), "pending"),
        "HB6": ((*filed, "WITHDRAWN BY AUTHOR", "Re-referred to the Committee on JUDICIARY",
                 "Read the third time and passed and ordered transmitted to the Senate."), "pending"),
        "HB7": ((*filed, "WITHDRAWN BY AUTHOR", "Amendment No. 1 read and adopted"), "pending"),
        "HB8": ((*filed, "Withdrawn from Committee and placed on the calendar"), "pending"),
        "HB9": ((*filed, "WITHDRAWN BY AUTHOR", "Re-referred to the Committee on JUDICIARY",
                 "Withdrawn by Author"), "withdrawn"),
        # A revival the validator withheld does not count.
        "HB10": ((*filed, "WITHDRAWN BY AUTHOR",
                  ("Re-referred to the Committee on JUDICIARY", "quarantined")), "withdrawn"),
        # Withdrawn, then swept at sine die: still dead, under the feed's last word.
        "HB11": ((*filed, "WITHDRAWN BY AUTHOR",
                  "Died in House Committee at Sine Die adjournment"), "died_in_committee"),
        "HB12": (filed, "pending"),
    }
    ids = {}
    for measure, (rows, _) in cases.items():
        ids[measure] = await _bill(db, sid, measure)
        await _actions(db, ids[measure], *rows)
    await _refresh(db, sid)
    got = {m: await _disposition(db, ids[m]) for m in cases}
    assert got == {m: want for m, (_, want) in cases.items()}
    for measure, (_, want) in cases.items():
        if want == "withdrawn":
            assert bill_outcome.outcome_of(got[measure]) == "dead"

    # The revival arrives on a later poll: the bill goes back to moving.
    await _actions(db, ids["HB4"], "Re-referred to the Committee on JUDICIARY", day=10)
    await _refresh(db, sid)
    assert await _disposition(db, ids["HB4"]) == "pending"
    await db.rollback()


async def test_an_act_stays_enacted_when_a_later_row_lands(db):
    """2025R HB1071 and HB1158 as the feed has them: the Act notice, then rows
    dated after it."""
    sid, _ = await _session(db)
    hb1071 = await _bill(db, sid, "HB1071")
    await _actions(
        db, hb1071,
        "Correctly enrolled and ordered transmitted to the Governor's Office.",
        "Notification that HB1071 is now Act 159",
        "Returned by the Committee with the recommendation that it do pass, concur in Senate "
        "Amendment No. 1",
    )
    hb1158 = await _bill(db, sid, "HB1158")
    await _actions(
        db, hb1158,
        "Notification that HB1158 is now Act 226",
        "Senate amendment # 1 read and concurred in.",
        "TO BE ENROLLED",
        "Correctly enrolled and ordered transmitted to the Governor's Office.",
    )
    await _refresh(db, sid)
    assert await _disposition(db, hb1071) == "enacted"
    assert await _disposition(db, hb1158) == "enacted"
    acts = await acts_register.acts_for_bills(db, [hb1071, hb1158])
    assert (acts[hb1071].act_number, acts[hb1158].act_number) == (159, 226)
    assert acts[hb1071].source == "bill_actions"
    await db.rollback()


async def test_reclassify_backfill_reports_changes_once(db):
    sid, code = await _session(db)
    bid = await _bill(db, sid, "HB1")
    await _actions(db, bid, "Filed", "WITHDRAWN BY AUTHOR", "Letter filed with the Chief Clerk")
    other = await _bill(db, sid, "HB2")
    await _actions(db, other, "Filed")
    await _refresh_bill_status(db, session_ids=[sid])
    changes = await reclassify_withdrawn.reclassify(db, code)
    assert changes == [(code, "HB1", "pending", "withdrawn", "Letter filed with the Chief Clerk")]
    assert await reclassify_withdrawn.reclassify(db, code) == []
    assert await reclassify_withdrawn.reclassify(db, "0000R") == []
    await db.rollback()


async def test_bills_api_filters_withdrawn_and_reports_outcome(endpoint_client):
    async with _scope() as db:
        sid, code = await _session(db)
        gone = await _bill(db, sid, "HB1")
        await _actions(db, gone, "Filed", "WITHDRAWN BY AUTHOR", "Letter filed with the Chief Clerk")
        act = await _bill(db, sid, "HB2")
        await _actions(db, act, "Filed", "Notification that HB2 is now Act 7")
        await _bill(db, sid, "HB3")
        await _refresh(db, sid)

    listed = endpoint_client.get(f"/api/bills?session_code={code}&disposition=withdrawn")
    assert listed.status_code == 200, listed.text
    assert [(b["bill_id"], b["disposition"], b["outcome"]) for b in listed.json()["bills"]] == [
        ("HB1", "withdrawn", "dead")
    ]
    everything = {b["bill_id"]: b for b in endpoint_client.get(f"/api/bills?session_code={code}").json()["bills"]}
    assert everything["HB2"]["outcome"] == "law" and everything["HB2"]["act_number"] == 7
    assert everything["HB3"]["outcome"] == "open" and everything["HB3"]["act_number"] is None
    detail = endpoint_client.get(f"/api/bills/HB1?session_code={code}").json()
    assert (detail["disposition"], detail["outcome"]) == ("withdrawn", "dead")
    assert endpoint_client.get(f"/api/bills?session_code={code}&disposition=moving").status_code == 422


# ---------------------------------------------------------------------------
# 3. Acts register reconciliation
# ---------------------------------------------------------------------------

PAGE_1 = (FIXTURES / "w109_acts_register_2025R_p1.html").read_bytes()
PAGE_2 = (FIXTURES / "w109_acts_register_2025R_p2.html").read_bytes()
ACT_TEXT = {n: (FIXTURES / f"w109_act{n}_2025R.txt").read_bytes() for n in (159, 226)}


def test_register_page_parses_act_and_bill():
    one, two = parse_register_page(PAGE_1.decode()), parse_register_page(PAGE_2.decode())
    assert (one.page, one.pages, two.page, two.pages) == (1, 2, 2, 2)
    assert RegisterAct(159, "HB1071") in one.acts and RegisterAct(226, "HB1158") in two.acts
    assert [a.act_number for a in one.acts] == [157, 158, 159, 160]
    assert parse_register_page("<html><body>No Acts found.</body></html>").acts == []


def test_bill_numbers_normalize_strictly():
    assert normalize_bill_number(" hb 1071 ") == "HB1071"
    assert normalize_bill_number("HB01071") == "HB1071"
    assert normalize_bill_number("SJR5") == "SJR5"
    for junk in ("", None, "HB", "1071", "HB1071A", "XB12", "HB1071 HB1072"):
        assert normalize_bill_number(junk) is None


def test_approval_date_comes_from_the_act_itself():
    text_159, text_226 = ACT_TEXT[159].decode(), ACT_TEXT[226].decode()
    assert approval_date(text_159, RegisterAct(159, "HB1071")) == date(2025, 2, 25)
    assert approval_date(text_226, RegisterAct(226, "HB1158")) == date(2025, 2, 27)
    # Another bill's or another Act's document gives no date.
    assert approval_date(text_159, RegisterAct(159, "HB1158")) is None
    assert approval_date(text_159, RegisterAct(160, "HB1071")) is None
    assert approval_date("Act 159 of the Regular Session HOUSE BILL 1071", RegisterAct(159, "HB1071")) is None


def _state(number: str, disposition: str = "pending", feed=(), ledger=None) -> BillState:
    return BillState(uuid.uuid4(), number, disposition, None, frozenset(feed), ledger)


def test_plan_matches_strictly_and_never_overwrites():
    bills = {
        "HB1071": _state("HB1071"),
        "HB1158": _state("HB1158", feed={226}),  # the feed has the notice, the bill is stuck
        "HB1437": _state("HB1437", "enacted", feed={158}),
        "SB98": _state("SB98", "enacted", feed={999}),
        "HB1157": _state("HB1157", "enacted", ledger=225),
        "HB1160": _state("HB1160", "enacted", ledger=300),
        "HB1196": _state("HB1196", "enacted"),  # enacted, Act number unknown
    }
    acts = [*parse_register_page(PAGE_1.decode()).acts, *parse_register_page(PAGE_2.decode()).acts,
            RegisterAct(500, "HB9999"), RegisterAct(501, "HB1071")]
    plan = plan_reconciliation(acts, bills)
    assert [(m.bill.bill_number, m.act.act_number) for m in plan.reconcile] == [
        ("HB1071", 159), ("HB1196", 160), ("HB1158", 226)
    ]
    assert [(m.bill.bill_number, recorded, m.act.act_number) for m, recorded in plan.conflicts] == [
        ("SB98", 999, 157), ("HB1160", 300, 227), ("HB1071", 159, 501)
    ]
    assert (plan.verified, plan.unmatched) == (2, 1)


class _Register:
    """The Acts list and the two Acts, served from the fixtures."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    async def __call__(self, url: str) -> bytes:
        self.urls.append(url)
        if "/Acts/SearchByRange" in url:
            return PAGE_1 if "start=0" in url else PAGE_2 if "start=20" in url else b""
        for number, body in ACT_TEXT.items():
            if f"file={number}.pdf" in url:
                return body
        raise httpx.ConnectError("no such document")


@pytest.fixture
def acts_world(monkeypatch):
    pauses: list[float] = []

    async def no_wait(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(sos_acts_reconciler, "session_scope", _scope)
    monkeypatch.setattr(sos_acts_reconciler, "_sleep", no_wait)
    monkeypatch.setattr(sos_acts_reconciler, "extract_text", lambda pdf: pdf.decode())
    return pauses


async def _ledger(code: str, rule: str = ACTS_RULE) -> list[dict]:
    async with _scope() as db:
        rows = await db.execute(
            text(
                "SELECT payload FROM anomalies WHERE rule = :r AND payload->>'session_code' = :c "
                "ORDER BY payload->>'bill_id'"
            ),
            {"r": rule, "c": code},
        )
        return [r[0] for r in rows]


async def _seed_acts_session() -> tuple[uuid.UUID, str, dict[str, uuid.UUID]]:
    async with _scope() as db:
        sid, code = await _session(db)
        ids = {m: await _bill(db, sid, m) for m in ("HB1071", "HB1158", "HB1437", "SB98", "HB1500")}
        # The feed never said these two became Acts.
        await _actions(db, ids["HB1071"], "TO BE ENROLLED",
                       "Correctly enrolled and ordered transmitted to the Governor's Office.")
        await _actions(db, ids["HB1158"], "TO BE ENROLLED",
                       "Correctly enrolled and ordered transmitted to the Governor's Office.")
        await _actions(db, ids["HB1437"], "Notification that HB1437 is now Act 158")
        await _actions(db, ids["SB98"], "Notification that SB98 is now Act 999")
        await _actions(db, ids["HB1500"], "Filed")
        await _refresh(db, sid)
    return sid, code, ids


async def test_reconciler_marks_hb1071_and_hb1158_enacted(acts_world, endpoint_client):
    sid, code, ids = await _seed_acts_session()
    async with _scope() as db:
        assert await _disposition(db, ids["HB1071"]) == "pending"
        assert await _disposition(db, ids["HB1158"]) == "pending"
    register = _Register()

    dry = await sos_acts_reconciler.run_session(code, dry_run=True, fetch=register, pause=1.0)
    assert dry["register_acts"] == 7 and dry["reconciled"] == 0
    assert dry["to_reconcile"] == [
        {"bill": "HB1071", "act": 159, "approved": "2025-02-25", "was": "pending"},
        {"bill": "HB1158", "act": 226, "approved": "2025-02-27", "was": "pending"},
    ]
    assert dry["conflicts"] == [{"bill": "SB98", "recorded_act": 999, "register_act": 157}]
    assert await _ledger(code) == [] and await _ledger(code, ACTS_CONFLICT_RULE) == []
    async with _scope() as db:
        assert await _disposition(db, ids["HB1071"]) == "pending"
    # One request at a time: a pause before the second list page and each Act.
    assert acts_world == [1.0, 1.0, 1.0]
    assert f"ddBienniumSession={code[:4]}%2F{code}" in register.urls[0]

    run = await sos_acts_reconciler.run_session(code, fetch=register, pause=0)
    assert (run["reconciled"], run["conflicts_recorded"], run["verified"], run["unmatched"]) == (2, 1, 1, 3)
    ledger = await _ledger(code)
    assert [(r["bill_id"], r["act_number"], r["approved_date"], r["previous_disposition"]) for r in ledger] == [
        ("HB1071", 159, "2025-02-25", "pending"),
        ("HB1158", 226, "2025-02-27", "pending"),
    ]
    assert ledger[0]["previous_status"].startswith("Correctly enrolled")
    assert ledger[0]["bill_uuid"] == str(ids["HB1071"]) and "SearchByRange" in ledger[0]["source_url"]
    conflict = await _ledger(code, ACTS_CONFLICT_RULE)
    assert [(c["bill_id"], c["recorded_act_number"], c["register_act_number"]) for c in conflict] == [
        ("SB98", 999, 157)
    ]
    async with _scope() as db:
        assert await _disposition(db, ids["HB1071"]) == "enacted"
        assert await _disposition(db, ids["HB1158"]) == "enacted"
        assert await _disposition(db, ids["HB1500"]) == "pending"
        # The next poll's rollup keeps them enacted.
        await _refresh(db, sid)
        assert await _disposition(db, ids["HB1071"]) == "enacted"
        assert await _disposition(db, ids["HB1158"]) == "enacted"
        # The Act number the feed recorded for SB98 was not overwritten.
        assert (await acts_register.acts_for_bills(db, [ids["SB98"]]))[ids["SB98"]].act_number == 999

    # Idempotent: a second run reads its own ledger and writes nothing.
    again = await sos_acts_reconciler.run_session(code, fetch=register, pause=0)
    assert (again["reconciled"], again["conflicts_recorded"], again["to_reconcile"]) == (0, 0, [])
    assert again["verified"] == 3 and len(again["conflicts"]) == 1
    assert await _ledger(code) == ledger and await _ledger(code, ACTS_CONFLICT_RULE) == conflict

    bill = endpoint_client.get(f"/api/bills/HB1071?session_code={code}").json()
    assert (bill["disposition"], bill["outcome"], bill["act_number"], bill["act_approved_date"]) == (
        "enacted", "law", 159, "2025-02-25"
    )
    listed = endpoint_client.get(f"/api/bills?session_code={code}&disposition=enacted").json()["bills"]
    assert {(b["bill_id"], b["act_number"]) for b in listed} >= {("HB1071", 159), ("HB1158", 226)}
    feed = endpoint_client.get("/api/anomalies?rule=acts_register_reconciliation&limit=200").json()
    mine = [a for a in feed if a["payload"].get("session_code") == code]
    assert any("HB1071 is Act 159" in a["explainer"] and "2025-02-25" in a["explainer"] for a in mine)


async def test_reconciler_survives_a_dead_source(acts_world):
    _, code, _ = await _seed_acts_session()

    async def down(url: str) -> bytes:
        raise httpx.ConnectTimeout("timed out")

    assert await sos_acts_reconciler.run_pass([code, "not-a-session"], fetch=down) == [
        {"session": code, "error": True},
        {"session": "not-a-session", "dry_run": False, "register_acts": 0, "verified": 0,
         "unmatched": 0, "to_reconcile": [], "conflicts": [], "reconciled": 0,
         "conflicts_recorded": 0},
    ]
    assert await _ledger(code) == []

    # An Act that cannot be read is still reconciled, without the date.
    async def no_pdfs(url: str) -> bytes:
        if "FTPDocument" in url:
            raise httpx.ReadTimeout("timed out")
        return await _Register()(url)

    run = await sos_acts_reconciler.run_session(code, fetch=no_pdfs, pause=0)
    assert run["reconciled"] == 2
    assert [(r["bill_id"], r["act_number"], r["approved_date"]) for r in await _ledger(code)] == [
        ("HB1071", 159, None), ("HB1158", 226, None)
    ]


async def _lease_minutes_left() -> float | None:
    async with _scope() as db:
        return await db.scalar(
            text("SELECT extract(epoch FROM expires_at - now()) / 60 FROM worker_leases WHERE name = :n"),
            {"n": sos_acts_reconciler.LEASE},
        )


async def test_reconciler_runs_daily_and_only_when_enabled(acts_world, monkeypatch):
    settings = get_settings()
    async with _scope() as db:
        await db.execute(
            text("DELETE FROM worker_leases WHERE name = :n"), {"n": sos_acts_reconciler.LEASE}
        )
    calls: list[list[str] | None] = []
    outcome: list[dict] = []

    async def fake_pass(sessions=None, *, dry_run=False, fetch=None):
        calls.append(sessions)
        return outcome

    monkeypatch.setattr(sos_acts_reconciler, "run_pass", fake_pass)
    monkeypatch.setattr(settings, "sos_acts_enabled", False)
    assert await sos_acts_reconciler.run_if_due() is None and calls == []
    assert await _lease_minutes_left() is None

    monkeypatch.setattr(settings, "sos_acts_enabled", True)
    assert await sos_acts_reconciler.run_if_due() == []
    assert await sos_acts_reconciler.run_if_due() is None  # not due again today
    assert len(calls) == 1
    assert 23 * 60 < await _lease_minutes_left() <= 24 * 60

    # The day is up. A pass that hit a dead source asks again within the hour.
    async with _scope() as db:
        await db.execute(
            text("UPDATE worker_leases SET expires_at = now() - interval '1 minute' WHERE name = :n"),
            {"n": sos_acts_reconciler.LEASE},
        )
    outcome.append({"session": "2025R", "error": True})
    assert await sos_acts_reconciler.run_if_due() == outcome
    assert len(calls) == 2 and 55 < await _lease_minutes_left() <= 60

    async def broken(sessions=None, *, dry_run=False, fetch=None):
        raise RuntimeError("boom")

    async with _scope() as db:
        await db.execute(
            text("UPDATE worker_leases SET expires_at = now() - interval '1 minute' WHERE name = :n"),
            {"n": sos_acts_reconciler.LEASE},
        )
    monkeypatch.setattr(sos_acts_reconciler, "run_pass", broken)
    assert await sos_acts_reconciler.run_if_due() is None  # logged, never raised


# ---------------------------------------------------------------------------
# 4. A hidden bill comes back on a new amendment
# ---------------------------------------------------------------------------


async def _hide(db, bid: uuid.UUID, *, days_ago: float = 2) -> uuid.UUID:
    oid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO editorial_overlays (id, jurisdiction, operator_id, operator_name, "
            "target_type, target_id, overlay_kind, slot, payload, created_by, updated_by, created_at) "
            "VALUES (:id, 'AR', 'op', 'Desk', 'bill', :b, 'hide_bill', 'hide', "
            "CAST(:p AS jsonb), 'op', 'op', now() - make_interval(secs => :s))"
        ),
        {"id": oid, "b": bid, "p": json.dumps({"reason": "Shell bill"}), "s": days_ago * 86400},
    )
    return oid


async def _amend(db, bid: uuid.UUID, number: str, *, days_ago: float = 0) -> None:
    await db.execute(
        text(
            "INSERT INTO amendments (id, bill_id, amendment_number, chamber, status, created_at) "
            "VALUES (:id, :b, :n, 'H', 'filed', now() - make_interval(secs => :s))"
        ),
        {"id": uuid.uuid4(), "b": bid, "n": number, "s": days_ago * 86400},
    )


async def _hidden(db, bid: uuid.UUID) -> bool:
    return await db.scalar(text("SELECT bill_is_hidden(:id)"), {"id": bid})


async def test_operator_hidden_bill_resurfaces_on_a_new_amendment(db):
    sid, _ = await _session(db)
    shell, quiet = await _bill(db, sid, "HB1"), await _bill(db, sid, "HB2")
    await _amend(db, shell, "1", days_ago=3)  # already there when the bill was hidden
    first = await _hide(db, shell)
    await _hide(db, quiet)
    assert (await hidden_bill_resurface.resurface_amended_bills(db))["overlays"] == 0
    assert await _hidden(db, shell) and await _hidden(db, quiet)

    await _amend(db, shell, "2")
    assert (await hidden_bill_resurface.resurface_amended_bills(db))["overlays"] == 1
    assert not await _hidden(db, shell) and await _hidden(db, quiet)
    row = (await db.execute(
        text("SELECT status, reconciled_by_source, updated_by FROM editorial_overlays WHERE id = :id"),
        {"id": first},
    )).one()
    assert tuple(row) == ("reconciled", "amendment_filed:H2", "official")
    audit = await db.scalar(
        text("SELECT action FROM editorial_overlay_audit WHERE overlay_id = :id ORDER BY id DESC LIMIT 1"),
        {"id": first},
    )
    assert audit == "reconcile"

    # Hidden again after that amendment: it holds until the next new one.
    again = await _hide(db, shell, days_ago=0)
    await db.execute(
        text("UPDATE editorial_overlays SET created_at = statement_timestamp() + interval '1 second' "
             "WHERE id = :id"), {"id": again},
    )
    assert (await hidden_bill_resurface.resurface_amended_bills(db))["overlays"] == 0
    assert await _hidden(db, shell)
    await db.execute(
        text("INSERT INTO amendments (id, bill_id, amendment_number, chamber, status, created_at) "
             "VALUES (gen_random_uuid(), :b, '3', 'S', 'filed', statement_timestamp() + interval '2 seconds')"),
        {"b": shell},
    )
    assert (await hidden_bill_resurface.resurface_amended_bills(db))["overlays"] == 1
    assert not await _hidden(db, shell)
    await db.rollback()


async def test_resurface_can_be_switched_off(db, monkeypatch):
    sid, _ = await _session(db)
    shell = await _bill(db, sid, "HB1")
    await _hide(db, shell)
    await _amend(db, shell, "1")
    monkeypatch.setattr(get_settings(), "hidden_bill_resurface_enabled", False)
    assert await hidden_bill_resurface.resurface_amended_bills(db) == {
        "overlays": 0, "ignores": 0, "dismissed": 0
    }
    assert await _hidden(db, shell)
    await db.rollback()


async def test_org_ignored_and_dismissed_bills_resurface(db):
    sid, code = await _session(db)
    amended, untouched = await _bill(db, sid, "HB1"), await _bill(db, sid, "HB2")
    tenant, lst = f"org:w109-{uuid.uuid4().hex[:10]}", "list-1"

    async def ignore(source_type: str, source_id: str, action: str, days_ago: float) -> None:
        await db.execute(
            text(
                "INSERT INTO watch_list_keyword_ignores (tenant_key, list_id, source_type, "
                "source_id, action, created_by, created_at) VALUES (:tk, :l, :t, :s, :a, 'user_1', "
                "now() - make_interval(secs => :age))"
            ),
            {"tk": tenant, "l": lst, "t": source_type, "s": source_id, "a": action,
             "age": days_ago * 86400},
        )

    await ignore("bill", str(amended), "ignored", 2)
    await ignore("bill", str(untouched), "ignored", 2)
    await ignore("hearing", str(amended), "ignored", 2)  # not a bill entry
    await db.execute(
        text(
            "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, dismissed, updated_at) "
            "VALUES (:tk, 'my-1', 'Water', CAST(:d AS jsonb), now() - interval '2 days'), "
            "(:tk, 'my-2', 'Taxes', CAST(:d2 AS jsonb), now() - interval '2 days')"
        ),
        {"tk": tenant, "d": json.dumps([f"{code}:HB1", f"{code}:HB2", f"bill:{code}:HB1"]),
         "d2": json.dumps([f"{code}:HB2"])},
    )
    assert await hidden_bill_resurface.resurface_amended_bills(db) == {
        "overlays": 0, "ignores": 0, "dismissed": 0
    }

    await _amend(db, amended, "1")
    counts = await hidden_bill_resurface.resurface_amended_bills(db)
    assert (counts["ignores"], counts["dismissed"]) == (1, 1)
    left = (await db.execute(
        text("SELECT source_type, source_id FROM watch_list_keyword_ignores WHERE tenant_key = :tk "
             "ORDER BY source_type, source_id"), {"tk": tenant},
    )).all()
    assert sorted(map(tuple, left)) == sorted([("bill", str(untouched)), ("hearing", str(amended))])
    groups = dict((await db.execute(
        text("SELECT watchlist_id, dismissed FROM tenant_watch_groups WHERE tenant_key = :tk"),
        {"tk": tenant},
    )).all())
    assert groups == {"my-1": [f"{code}:HB2"], "my-2": [f"{code}:HB2"]}
    audit = [r[0] for r in await db.execute(
        text("SELECT action FROM org_audit_events WHERE tenant_key = :tk ORDER BY action"), {"tk": tenant},
    )]
    assert audit == ["list.dismissed.resurface", "list.radar.resurface"]
    archived = (await db.execute(
        text("SELECT actor_id, delete_reason FROM tenant_row_archive WHERE tenant_key = :tk "
             "AND table_name = 'watch_list_keyword_ignores'"), {"tk": tenant},
    )).all()
    assert [tuple(r) for r in archived] == [("system:amendment", "amendment_resurface")]

    # Put out of sight again after the amendment: left alone.
    await ignore("bill", str(amended), "ignored", -1)
    await db.execute(
        text("UPDATE tenant_watch_groups SET dismissed = CAST(:d AS jsonb), "
             "updated_at = now() + interval '1 day' WHERE tenant_key = :tk AND watchlist_id = 'my-1'"),
        {"tk": tenant, "d": json.dumps([f"{code}:HB1"])},
    )
    assert await hidden_bill_resurface.resurface_amended_bills(db) == {
        "overlays": 0, "ignores": 0, "dismissed": 0
    }
    await db.rollback()


async def test_resurfaced_bill_gets_its_amendment_alert(db):
    """bill_watchers leaves hidden bills out, so the amendment that brings a
    bill back has to be reported in the same pass."""
    sid, _ = await _session(db)
    shell = await _bill(db, sid, "HB1")
    user = uuid.uuid4()
    await db.execute(
        text("INSERT INTO users (id, clerk_user_id, email) VALUES (:id, :c, :e)"),
        {"id": user, "c": f"user_w109_{user.hex[:10]}", "e": f"w109-{user.hex[:10]}@example.com"},
    )
    await db.execute(
        text("INSERT INTO tracked_bills (user_id, bill_id) VALUES (:u, :b)"), {"u": user, "b": shell}
    )
    await _hide(db, shell)
    await _amend(db, shell, "1")

    async def events() -> int:
        return await db.scalar(
            text("SELECT count(*) FROM alert_events WHERE user_id = :u AND bill_id = :b "
                 "AND event_type = 'amendment_filed'"), {"u": user, "b": shell},
        )

    await alert_events.emit_amendment_filed_events(db)
    assert await events() == 0  # hidden: nothing to report

    await hidden_bill_resurface.resurface_amended_bills(db)
    await alert_events.emit_amendment_filed_events(db)
    assert await events() == 1
    await db.rollback()


async def test_alert_pass_resurfaces_before_it_reports_amendments(db, monkeypatch):
    order: list[str] = []

    async def resurface(_db):
        order.append("resurface")
        return {}

    async def amendments(_db):
        order.append("amendment_filed")
        return 0

    async def agenda(_db):
        order.append("agenda_amendment")
        return 0

    monkeypatch.setattr(alert_events, "resurface_amended_bills", resurface)
    monkeypatch.setattr(alert_events, "emit_amendment_filed_events", amendments)
    monkeypatch.setattr(alert_events, "emit_agenda_amendment_events", agenda)
    await alert_events.emit_alert_events(db)
    assert order == ["resurface", "amendment_filed", "agenda_amendment"]

    # A failure there is logged and the alerts still go out.
    async def broken(_db):
        raise RuntimeError("boom")

    order.clear()
    monkeypatch.setattr(alert_events, "resurface_amended_bills", broken)
    await alert_events.emit_alert_events(db)
    assert order == ["amendment_filed", "agenda_amendment"]
    await db.rollback()
