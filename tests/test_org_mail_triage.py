"""The amendment triage tag in organization mail (org_mail/triage.py).

Amendment alerts, the evening digest and the weekly report tag each amendment
whose text is on file "[Substantive]", "[Technical]" or "[Cosmetic]" with a
short reason, escaped in HTML and free of em and en dashes in both parts. The
texts are read in one query per mail build and not at all without amendments.
A missing text, a blank one, a failed read or a failed classification leaves
the amendment untagged and the email still goes.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event

from legtrack_platform.org_mail import evening, jobs, templates, triage
from tests.test_org_mail import _college, _db, _run, _seed, _sql, dry  # noqa: F401

HEADER = (
    "*XYZ123* 01/19/2027 10:15:20 AM XYZ123\n"
    "Stricken language would be deleted from and underlined language would be added.\n"
    "Hall of the House of Representatives\n"
    "96th General Assembly - Regular Session, 2027\n"
    "Amendment No. 1 to House Bill No. 1001\n"
    "Amend House Bill No. 1001 as originally introduced:\n"
)
SUBSTANTIVE = HEADER + (
    'Page 2, line 5, delete "$250,000" and substitute "$1,500,000"\n'
    "AND\n"
    'Page 2, line 6, delete "general revenue" and substitute "special revenue"\n'
)
TECHNICAL = HEADER + "Page 4, line 1, appropriately renumber the subsequent sections\n"
COSMETIC = HEADER + "Add Representatives Doe and Roe as cosponsors of the bill.\n"
DASHES = ("\u2014", "\u2013")  # em, en


# ---------------------------------------------------------------------------
# The tag
# ---------------------------------------------------------------------------


def test_tag_for_each_level():
    s, t, c = (triage.tag_for(x) for x in (SUBSTANTIVE, TECHNICAL, COSMETIC))
    assert (s.level, s.marker) == ("substantive", "[Substantive]")
    assert s.line == "[Substantive] Dollar or appropriation change across 2 edits."
    assert (t.level, t.line) == ("technical", "[Technical] Section renumbering.")
    assert (c.level, c.line) == ("cosmetic", "[Cosmetic] Cosponsor change.")


@pytest.mark.parametrize("body", [None, "", "   \n\t", 42])
def test_no_text_no_tag(body):
    assert triage.tag_for(body) is None


def test_a_failed_classification_is_no_tag_not_cosmetic(monkeypatch):
    def boom(_text):
        raise RuntimeError("classifier bug")

    monkeypatch.setattr(triage, "classify_amendment_text", boom)
    assert triage.tag_for(COSMETIC) is None


def test_dashes_become_plain_punctuation(monkeypatch):
    class Fake:
        level, label, summary_line = (
            "technical",
            "Technical",
            "Technical: pages 2\u20134 \u2014 renumbered.",
        )

    monkeypatch.setattr(triage, "classify_amendment_text", lambda _t: Fake)
    tag = triage.tag_for("anything")
    assert tag.line == "[Technical] Pages 2-4, renumbered."
    assert triage.plain("a \u2013 b \u2014 c") == "a, b, c"


def test_designation():
    assert triage.designation("House", "1") == "H1"
    assert triage.designation("s", " 12 ") == "S12"
    assert triage.designation(None, "3") == "H3"
    assert triage.designation("H", "") is None


def test_the_amendment_email_escapes_the_tag_in_html_and_keeps_it_in_text():
    tag = triage.Tag("substantive", "Substantive", 'Adds <script>alert("x")</script> & more.')
    item = templates.AmendItem(
        id="2027R:HB1001|H1",
        bill_key="2027R:HB1001",
        bill_id="HB1001",
        des="H1",
        status="Filed",
        filed="2027-01-20",
        title="An act",
        pdf="https://example.com/a.pdf",
        desk_url="https://app.example/#/amendments",
        triage=tag,
    )
    plain_item = templates.AmendItem(**{**item.__dict__, "id": "2027R:HB1001|H2", "des": "H2"})
    plain_item.triage = None
    r = templates.amendment_email(
        "now",
        [templates.AmendGroup("my-1", "Higher education", [item, plain_item])],
        to="reader@example.com",
        org_name=None,
        day_label=None,
        change_url=None,
        change_note=None,
    )
    assert "<script>" not in r.html
    assert (
        "<strong>[Substantive]</strong> Adds &lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;"
        " &amp; more." in r.html
    )
    assert '  [Substantive] Adds <script>alert("x")</script> & more.' in r.text
    # One tag for the tagged amendment; none invented for the other.
    assert r.html.count("[Substantive]") == 1 and "[Cosmetic]" not in r.html
    assert r.text.count("[") == 1


# ---------------------------------------------------------------------------
# One read per mail build
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _counted():
    """A session and the statements that read amendment_texts through it."""
    engine, db = await _db()
    reads: list[str] = []

    def count(_conn, _cursor, statement, *_args):
        if "amendment_texts" in statement:
            reads.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        yield db, reads
    finally:
        await db.close()
        await engine.dispose()


async def _amendments(seed: dict, texts: dict[str, str | None], filed: date | None = None):
    """Amendment rows on the seed's bill; a text row for each designation with text."""
    for des, body in texts.items():
        aid = uuid.uuid4()
        await _sql(
            "INSERT INTO amendments (id, bill_id, amendment_number, chamber, filed_date, status) "
            "VALUES ($1,$2,$3,$4,$5,'filed')",
            aid,
            seed["bill"],
            des[1:],
            des[0],
            filed or date(2027, 1, 20),
        )
        if body is not None:
            await _sql(
                "INSERT INTO amendment_texts (id, amendment_id, text_content, extract_status) "
                "VALUES ($1,$2,$3,'ok')",
                uuid.uuid4(),
                aid,
                body,
            )


def _college_many(seed: dict, found_at: datetime, designations: list[str]) -> dict:
    stamp = found_at.isoformat().replace("+00:00", "Z")
    return {
        "amendments": [
            [seed["key"], d, found_at.date().isoformat(), "filed"] for d in designations
        ],
        "found": {f"{seed['key']}|{d}": stamp for d in designations},
    }


TEXTS = {"H1": SUBSTANTIVE, "H2": TECHNICAL, "H3": COSMETIC, "H4": None, "H5": "   \n"}


def _assert_tagged(html: str, body: str) -> None:
    for marker in ("[Substantive]", "[Technical]", "[Cosmetic]"):
        assert html.count(f"<strong>{marker}</strong>") == 1, marker
        assert body.count(marker) == 1, marker
    assert "Dollar or appropriation change across 2 edits." in body
    assert "Section renumbering." in body and "Cosponsor change." in body
    for dash in DASHES:
        assert dash not in html and dash not in body


@pytest.mark.asyncio
async def test_amendment_alert_tags_every_amendment_with_text_in_one_read(dry, monkeypatch):  # noqa: F811
    run = _run()
    seed = await _seed(run)
    await _amendments(seed, TEXTS)
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    college = _college_many(seed, now - timedelta(hours=1), list(TEXTS))
    sent = []

    async def capture(_db, m):
        sent.append(m)
        return "dry_run"

    monkeypatch.setattr(jobs, "deliver", capture)
    async with _counted() as (db, reads):
        await jobs.amendment_alerts(db, now, college)
    assert len(reads) == 1
    (m,) = [m for m in sent if m.owner_key == f"user:{seed['clerk']}"]
    assert m.items == sorted(f"{seed['key']}|{d}" for d in TEXTS)
    _assert_tagged(m.html, m.text)
    # H4 has no text and H5 a blank one: listed, untagged.
    assert "House amendment 4" in m.text and "House amendment 5" in m.text
    assert m.text.count("[") == 3


@pytest.mark.asyncio
async def test_amendment_alert_without_amendments_reads_no_text(dry, monkeypatch):  # noqa: F811
    run = _run()
    await _seed(run)
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    # A find on a bill nobody watches: no mail, no read.
    college = {
        "amendments": [["2027R:HB999999", "H1", "2027-01-20", "filed"]],
        "found": {"2027R:HB999999|H1": "2027-01-20T14:00:00Z"},
    }
    async with _counted() as (db, reads):
        await jobs.amendment_alerts(db, now, college)
    assert reads == []
    async with _counted() as (db, reads):
        assert await triage.amendment_tags(db, []) == {}
    assert reads == []


@pytest.mark.asyncio
async def test_amendment_alert_still_sends_when_the_text_read_fails(dry, monkeypatch):  # noqa: F811
    run = _run()
    seed = await _seed(run)
    await _amendments(seed, {"H1": SUBSTANTIVE})
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    college = _college(seed, now - timedelta(hours=1))
    sent = []

    async def capture(_db, m):
        sent.append(m)
        return "dry_run"

    real_text = triage.text

    def broken(sql: str):
        # The texts read names a column that is not there: Postgres rejects it.
        return real_text(sql.replace("t.text_content", "t.no_such_column"))

    monkeypatch.setattr(jobs, "deliver", capture)
    monkeypatch.setattr(triage, "text", broken)
    async with _counted() as (db, _reads):
        await jobs.amendment_alerts(db, now, college)
        # The failed read rolled back to its savepoint; the session still works.
        assert (await db.execute(real_text("SELECT 1"))).scalar() == 1
    (m,) = [m for m in sent if m.owner_key == f"user:{seed['clerk']}"]
    assert "House amendment 1" in m.text and "[" not in m.text


@pytest.mark.asyncio
async def test_amendment_tags_survive_a_classifier_failure(monkeypatch):
    run = _run()
    seed = await _seed(run)
    await _amendments(seed, {"H1": SUBSTANTIVE, "H2": COSMETIC})

    def flaky(body):
        if "cosponsor" in body:
            raise ValueError("bad parse")
        return real(body)

    real = triage.classify_amendment_text
    monkeypatch.setattr(triage, "classify_amendment_text", flaky)
    async with _counted() as (db, reads):
        tags = await triage.amendment_tags(db, {(seed["key"], "H1"), (seed["key"], "H2")})
    assert len(reads) == 1
    assert {k[1]: v.marker for k, v in tags.items()} == {"H1": "[Substantive]"}


@pytest.mark.asyncio
async def test_evening_digest_tags_amendments_in_one_read(dry):  # noqa: F811
    run = _run()
    seed = await _seed(run)
    await _amendments(seed, TEXTS)
    now = datetime(2027, 1, 20, 23, 30, tzinfo=UTC)
    college = _college_many(seed, now - timedelta(hours=2), list(TEXTS))
    async with _counted() as (db, reads):
        d = await evening.build(
            db,
            f"user:{seed['clerk']}",
            seed["clerk"],
            now,
            college,
            since=now - timedelta(hours=6),
        )
    assert len(reads) == 1
    assert d is not None and [b.bill_id for b in d.bills] == [seed["measure"]]
    r = d.render()
    _assert_tagged(r.html, r.text)
    tagged = [x.triage for x in d.bills[0].lines if x.triage]
    assert [t.level for t in tagged] == ["substantive", "technical", "cosmetic"]


@pytest.mark.asyncio
async def test_evening_digest_without_amendments_reads_no_text(dry):  # noqa: F811
    run = _run()
    seed = await _seed(run)
    now = datetime(2027, 1, 20, 23, 30, tzinfo=UTC)
    async with _counted() as (db, reads):
        d = await evening.build(
            db, f"user:{seed['clerk']}", seed["clerk"], now, None, since=now - timedelta(hours=6)
        )
    assert reads == [] and d is not None and d.empty


@pytest.mark.asyncio
async def test_weekly_report_tags_the_week_s_amendments_in_one_read():
    run = _run()
    seed = await _seed(run)
    await _amendments(seed, TEXTS, filed=date(2027, 1, 20))
    async with _counted() as (db, reads):
        moved, _quiet = await jobs.week_of(
            db, [seed["key"]], date(2027, 1, 16), date(2027, 1, 22), seed["list"]
        )
    assert len(reads) == 1
    (b,) = moved
    assert {nm: t.marker for nm, t in b.amendment_tags.items()} == {
        "House amendment 1": "[Substantive]",
        "House amendment 2": "[Technical]",
        "House amendment 3": "[Cosmetic]",
    }
    # The report shows four amendments at most; widen it to see all three tags.
    b.amendments.sort()
    r = templates.weekly_report_email(
        to="reader@example.com",
        org_name=None,
        report_name="Higher education",
        week_label="January 22",
        statement=None,
        moved=moved,
        quiet=0,
        report_url="https://app.example/#/reports/x",
        owner_email=None,
    )
    _assert_tagged(r.html, r.text)
