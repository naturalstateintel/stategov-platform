"""Cross-type digest renderer: pure unit tests, no DB.

`_digest_item` normalizes ANY subscribable row into one item shape and
`_render_digest` turns a recipient's batch into a single email ranked by
urgency. This file is the acceptance surface for that pair:
  1. A mixed batch renders as ONE email, in the documented section order.
  2. Urgency, not category, is the hierarchy: an item hanging on a meeting
     inside 48 hours leads the email expanded, everything else is one line.
  3. Per-item provenance matches the per-event email for the same row: same
     headline wording, raw ArkLeg action verbatim, only links we can derive.
     The digest demotes provenance behind a link, it never drops it.
  4. The plain-text body stays in lockstep with the HTML: same headlines, same
     sections, same URLs.
  5. Nothing is fabricated: a missing action is omitted, an underivable
     link is omitted rather than pointed at a 404.
  6. An empty batch returns None: a quiet period has no email to send.

Dispatch behavior (which rows are selected, batched, stamped) is not tested
here; that lives in the DB-backed test_notifier_policy.
"""

import datetime
import re
import types

import pytest
from bs4 import BeautifulSoup

from legtrack_platform.workers import notifier

# Every urgency assertion in this file is relative to one frozen instant, so a
# test that passes today still passes in November. The renderer reads the clock
# through exactly one seam for this reason.
_NOW = datetime.datetime(2026, 8, 5, 12, 0, tzinfo=datetime.UTC)


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    """Only web_base_url matters to the renderer; nothing here sends."""
    monkeypatch.setattr(
        notifier,
        "get_settings",
        lambda: types.SimpleNamespace(web_base_url="https://floor.stategov.io"),
    )
    monkeypatch.setattr(notifier, "_now_utc", lambda: _NOW)


def _hours_out(hours: float) -> str:
    """An ISO meeting_date `hours` from the frozen now."""
    return (_NOW + datetime.timedelta(hours=hours)).isoformat()


def _bill_row(event_type: str, **overrides):
    row = {
        "event_type": event_type,
        "payload": {},
        "bill_number": "HB1234",
        "chamber": "H",
        "title": "An act concerning water rights",
        "status": "READ FIRST TIME",
        "last_action_date": datetime.datetime(2026, 7, 30, 15, 0, tzinfo=datetime.UTC),
        "session_code": "2025R",
    }
    row.update(overrides)
    return types.SimpleNamespace(**row)


def _payload_row(event_type: str, payload: dict):
    """A row with NO bill columns joined — the document/agenda shape."""
    return types.SimpleNamespace(event_type=event_type, payload=payload)


_MEETING = "2026-08-04T14:00:00+00:00"


# ── Grouping ───────────────────────────────────────────────────────────────


def test_mixed_batch_renders_one_email_in_fixed_group_order():
    """Five event types, one email, items in the documented group order
    regardless of the order they arrived in."""
    items = [
        notifier._digest_item(
            _payload_row(
                "document_added",
                {
                    "committee_name": "House Public Health",
                    "document_label": "Handout A",
                    "document_url": "https://arkleg.example/doc.pdf",
                    "meeting_date": _MEETING,
                },
            )
        ),
        notifier._digest_item(_bill_row("topic_match", payload={"matched_terms": ["opioid"]})),
        notifier._digest_item(
            _payload_row(
                "agenda_published",
                {
                    "committee_name": "Senate Judiciary",
                    "meeting_date": _MEETING,
                    "location": "Room B",
                    "agenda_pdf_url": "https://arkleg.example/agenda.pdf",
                },
            )
        ),
        notifier._digest_item(
            _bill_row("vote_recorded", payload={"chamber": "S", "yeas": 21, "nays": 12})
        ),
        notifier._digest_item(
            _bill_row("status_changed", payload={"new_disposition": "enacted"})
        ),
    ]
    subject, html, text_body = notifier._render_digest(items, "to@example.com")

    # Nothing here hangs on a meeting inside 48h, so nothing is urgent, and
    # the subject is the honest count of distinct changes.
    assert subject == "5 changes"
    assert notifier.DIGEST_SECTION_URGENT not in text_body
    # Group headings are gone (hierarchy is urgency now) but the order they
    # encoded still governs the reading order of the routine block.
    order = [
        text_body.index(h)
        for h in (
            "HB1234: Enacted",
            "HB1234: Senate vote 21-12",
            "Senate Judiciary: agenda posted",
            "New document posted for House Public Health",
        )
    ]
    assert order == sorted(order)
    # Every item made it into the one email, watch-term matches under their own
    # section rather than mixed into the routine list.
    assert "New filing matches your watch" in text_body
    assert "Matched terms: opioid" in text_body
    assert text_body.index(notifier.DIGEST_SECTION_ROUTINE) < text_body.index(
        notifier.DIGEST_SECTION_TOPICS
    )
    assert text_body.index(notifier.DIGEST_SECTION_TOPICS) < text_body.index(
        "New filing matches your watch"
    )
    for headline in (
        "HB1234: Enacted",
        "HB1234: Senate vote 21-12",
        "Senate Judiciary: agenda posted",
        "New document posted for House Public Health",
    ):
        assert headline in html


def test_group_map_and_order_are_consistent():
    """Every mapped group is displayable, and the fallback group is last."""
    assert set(notifier.DIGEST_GROUPS.values()) <= set(notifier.DIGEST_GROUP_ORDER)
    assert notifier.DIGEST_GROUP_ORDER[-1] == notifier.DIGEST_OTHER_GROUP
    assert notifier.DIGEST_GROUP_ORDER == (
        "Status changes",
        "Floor and committee actions",
        "Votes",
        "Hearings & agendas",
        "Amendments",
        "Documents",
        "Watch-term matches",
        "Watch list additions",
        "New bills filed",
        "Other updates",
    )


def test_unmapped_event_type_lands_in_other_updates():
    """An event type outside the map is never silently dropped from a
    subscriber's digest. It sorts last and still renders with whatever
    provenance the row carries."""
    unmapped = notifier._digest_item(_bill_row("some_future_type"))
    assert unmapped["group"] == "Other updates"
    mapped = notifier._digest_item(_bill_row("status_changed"))
    _, _, text_body = notifier._render_digest([unmapped, mapped], "to@example.com")
    assert "HB1234: Some future type" in text_body
    assert text_body.index("HB1234: Updated") < text_body.index("HB1234: Some future type")
    # Its provenance is one click away, not gone.
    assert "Verify on ArkLeg: https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1234.pdf" in text_body
    assert "Bills/Detail" not in text_body


# ── Provenance ─────────────────────────────────────────────────────────────


def test_bill_item_carries_action_timestamp_and_both_links():
    """The ITEM contract is unchanged by the redesign: it still carries the raw
    action, its timestamp, and both links, source first. What changed is where
    a routine ROW puts them."""
    item = notifier._digest_item(
        _bill_row("status_changed", payload={"new_disposition": "enacted"})
    )
    assert item["raw_action"] == "READ FIRST TIME"
    assert item["action_ts"] == "Jul 30, 2026 10:00 AM CT"
    assert item["links"] == [
        ("Verify on ArkLeg", notifier._arkleg_url("HB1234", "2025R")),
        ("Open in StateGov", "https://floor.stategov.io/bills/HB1234?session=2025R"),
    ]

    _, html, text_body = notifier._render_digest([item], "to@example.com")
    # A routine row is one line: headline, date, and the source link the raw
    # action now lives behind. The action itself is not inline any more.
    assert "HB1234: Enacted (Jul 30)" in text_body
    assert "Latest action" not in text_body
    assert "Verify on ArkLeg: https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1234.pdf" in text_body
    assert "Bills/Detail" not in text_body
    # Direct bill PDF link — never the HTML Bills/Detail page.
    assert "FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1234.pdf" in html
    assert "Bills/Detail" not in html
    assert notifier._esc_attr("https://example.org/?a=1&b=2") == "https://example.org/?a=1&amp;b=2"


def test_digest_headline_matches_the_per_event_email_headline():
    """The branch logic lives in ONE place — a digest item can't drift from the
    wording of the same row's per-event email."""
    for row in (
        _bill_row("status_changed", payload={"new_disposition": "died_in_committee"}),
        _bill_row("vote_recorded", payload={"chamber": "H", "yeas": 51, "nays": 30}),
        _bill_row("hearing_scheduled", payload={"meeting_date": _MEETING}),
        _bill_row("agenda_amendment", payload={"amendment_number": "H1"}),
        _bill_row("recommended_for_study"),
        _bill_row("topic_match", payload={"matched_terms": ["opioid", "fentanyl"]}),
    ):
        _, _, per_event_text = notifier._render_email(row, "to@example.com")
        headline = notifier._display_headline(notifier._digest_item(row))
        assert headline in per_event_text


def test_agenda_and_document_headlines_match_their_per_event_emails():
    """Parity for the two NON-bill paths too. `_digest_item` reaches their
    wording helpers through a different call than the per-event renderers do,
    which is exactly where a drift would hide."""
    agenda_payload = {
        "committee_name": "Senate Judiciary",
        "meeting_date": _MEETING,
        "location": "Room B",
        "agenda_pdf_url": "https://arkleg.example/agenda.pdf",
    }
    for etype in ("agenda_published", "agenda_revised"):
        row = _payload_row(etype, dict(agenda_payload))
        _, _, per_event_text = notifier._render_committee_agenda_email(row, "to@example.com")
        assert notifier._digest_item(row)["headline"] in per_event_text

    doc_payload = {
        "committee_name": "House Public Health",
        "document_label": "Handout A",
        "document_url": "https://arkleg.example/doc.pdf",
        "meeting_date": _MEETING,
        "matched_terms": ["opioid"],
    }
    for etype in ("document_added", "document_removed", "document_revised", "topic_match"):
        row = _payload_row(etype, dict(doc_payload))
        _, _, per_event_text = notifier._render_meeting_email(row, "to@example.com")
        assert notifier._digest_item(row)["headline"] in per_event_text


def test_agenda_and_document_items_carry_their_own_provenance():
    agenda = notifier._digest_item(
        _payload_row(
            "agenda_revised",
            {
                "committee_name": "Senate Judiciary",
                "meeting_date": _MEETING,
                "location": "Room B",
                "agenda_pdf_url": "https://arkleg.example/agenda.pdf",
                "matched_terms": ["bail"],
            },
        )
    )
    assert agenda["detail_lines"] == [
        "Committee: Senate Judiciary",
        "When: Tue Aug 4 · 9:00 AM CT",
        "Location: Room B",
        "Matched terms: bail",
    ]
    assert agenda["links"] == [
        ("View the agenda PDF", "https://arkleg.example/agenda.pdf")
    ]

    doc = notifier._digest_item(
        _payload_row(
            "document_added",
            {
                "committee_name": "House Public Health",
                "document_label": "Handout A",
                "document_url": "https://arkleg.example/doc.pdf",
            },
        )
    )
    assert doc["detail_lines"] == [
        "Committee: House Public Health",
        "Document: Handout A",
    ]
    # No StateLeg deep link exists for a meeting document — none is invented.
    assert doc["links"] == [("Verify on ArkLeg", "https://arkleg.example/doc.pdf")]
    _, _, text_body = notifier._render_digest([agenda, doc], "to@example.com")
    assert "Open in StateGov" not in text_body


def test_partial_row_without_bill_columns_normalizes():
    """A document-sourced row arrives with no bill columns joined (the tenant
    query LEFT JOINs bills) — it must normalize, not AttributeError."""
    item = notifier._digest_item(
        types.SimpleNamespace(
            event_type="topic_match",
            payload={
                "committee_name": "House Public Health",
                "document_label": "Handout A",
                "document_url": "https://arkleg.example/doc.pdf",
                "matched_terms": ["opioid"],
            },
        )
    )
    assert item["group"] == "Watch-term matches"
    assert item["raw_action"] is None
    _, _, text_body = notifier._render_digest([item], "to@example.com")
    assert "A hearing document matches “opioid”: House Public Health" in text_body
    assert "Latest action" not in text_body


# ── Nothing fabricated ─────────────────────────────────────────────────────


def test_missing_source_link_is_omitted_not_faked():
    """A malformed session code means we can't build a confident ArkLeg URL —
    the line disappears rather than pointing a staffer at a 404."""
    item = notifier._digest_item(_bill_row("status_changed", session_code="20"))
    assert item["links"] == []
    _, html, text_body = notifier._render_digest([item], "to@example.com")
    assert "Verify on ArkLeg" not in text_body
    assert "arkleg.state.ar.us" not in html
    assert "Open in StateGov: https://floor.stategov.io/bills/HB1234?session=2025R" not in text_body


def test_missing_raw_action_renders_none_and_no_timestamp():
    """An urgent item still quotes the action verbatim, and a bill with no
    action on file reads "(none)" rather than inventing one."""
    item = notifier._digest_item(
        _bill_row(
            "hearing_scheduled",
            status=None,
            last_action_date=None,
            payload={"meeting_date": _hours_out(6)},
        )
    )
    _, html, text_body = notifier._render_digest([item], "to@example.com")
    assert "Latest action" not in text_body
    assert "(none)" not in html
    # No timestamp line. Asserted on the item, not by scanning the body for
    # " CT", because substrate text can contain that string.
    assert item["action_ts"] == ""


def test_empty_batch_returns_none():
    """A quiet period is structurally unsendable: there is no body to hand
    Resend."""
    assert notifier._render_digest([], "to@example.com") is None


# ── Watch-term digest wording (the shipped path) ───────────────────────────


def test_all_topic_match_batch_keeps_todays_subject():
    one = [notifier._digest_item(_bill_row("topic_match", payload={"matched_terms": ["tax"]}))]
    assert notifier._render_digest(one, "to@example.com")[0] == "HB1234: new filing matching “tax” · An act concerning water rights"

    # Three DISTINCT bills, not the same item three times: a batch built from
    # one repeated object would also pass if grouping deduped or dropped rows.
    three = [
        notifier._digest_item(
            _bill_row("topic_match", bill_number=num, payload={"matched_terms": ["tax"]})
        )
        for num in ("HB1234", "HB2345", "SB99")
    ]
    subject, html, text_body = notifier._render_digest(three, "to@example.com")
    assert subject == "3 new filings match your watch terms"
    assert "new filings matched your watch terms" in text_body
    # Every distinct item survives into the one group it belongs to.
    for num in ("HB1234", "HB2345", "SB99"):
        assert f"{num}: New filing matches your watch" in text_body
        assert "Matched terms: tax" in text_body
        assert f"{num}: New filing matches your watch" in html
        assert "Matched terms: tax" in html
    assert text_body.count(notifier.DIGEST_SECTION_TOPICS) == 1


# ── Escaping ───────────────────────────────────────────────────────────────


def test_hostile_text_is_escaped_in_html():
    item = notifier._digest_item(
        _payload_row(
            "agenda_published",
            {
                "committee_name": '<script>alert("x")</script>',
                "meeting_date": _MEETING,
                "agenda_pdf_url": "https://arkleg.example/a.pdf?a=1&b=2",
            },
        )
    )
    _, html, text_body = notifier._render_digest([item], "to@example.com")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert 'a=1&amp;b=2' in html
    # The text body is not HTML — it carries the substrate value verbatim.
    assert '<script>alert("x")</script>' in text_body


def test_ampersand_in_substrate_text_is_escaped():
    """"Budget & Finance" must not become a stray entity start, and an
    already-encoded value must not silently decode into markup."""
    item = notifier._digest_item(
        _payload_row(
            "agenda_published",
            {"committee_name": "Budget &lt;b&gt; Finance", "meeting_date": _MEETING},
        )
    )
    _, html, _ = notifier._render_digest([item], "to@example.com")
    assert "Budget &amp;lt;b&amp;gt; Finance" in html
    assert "<b>" not in html


def test_non_http_link_is_dropped_not_escaped_into_an_href():
    """Quoting a javascript: URL makes it well-formed, not safe. Payload
    URLs that aren't http(s) lose their link entirely."""
    item = notifier._digest_item(
        _payload_row(
            "document_added",
            {
                "committee_name": "Judiciary",
                "document_label": "Exhibit A",
                "document_url": "javascript:alert(1)",
            },
        )
    )
    assert item["links"] == []
    _, html, text_body = notifier._render_digest([item], "to@example.com")
    assert "javascript:" not in html
    assert "javascript:" not in text_body


# ── Row-shape defenses ─────────────────────────────────────────────────────


def test_explicit_event_type_carries_a_row_that_lacks_the_column():
    """A query that filters on one type without selecting the column still
    renders that type's wording — passing it explicitly is the contract."""
    row = types.SimpleNamespace(
        payload={"matched_terms": ["water rights"]},
        bill_number="HB1234",
        chamber="H",
        title="An act",
        status="READ FIRST TIME",
        last_action_date=None,
        session_code="2025R",
    )
    item = notifier._digest_item(row, "topic_match")
    assert item["event_type"] == "topic_match"
    assert item["group"] == "Watch-term matches"
    assert item["headline"] == "HB1234: new filing matching “water rights”"


def test_non_list_matched_terms_does_not_quote_every_character():
    row = _bill_row("topic_match", payload={"matched_terms": "water"})
    item = notifier._digest_item(row)
    assert item["headline"] == "HB1234: new filing matching your watch terms"


def test_null_new_disposition_falls_back_instead_of_raising():
    """A JSONB null in the payload must not raise out of the renderer and
    abort a poll that has already sent per-event email."""
    row = _bill_row("status_changed", payload={"new_disposition": None})
    item = notifier._digest_item(row)
    assert item["headline"] == "HB1234: Updated"


def test_non_string_payload_text_does_not_raise_out_of_the_normalizer():
    """JSONB holds whatever was written into it. A numeric committee name or
    document label must degrade, not raise — an exception here aborts a poll
    that has already sent per-event email and rolls its stamps back."""
    item = notifier._digest_item(
        _payload_row("document_added", {"committee_name": 12345, "document_label": {"a": 1}})
    )
    assert item["group"] == "Documents"
    assert item["detail_lines"] == []
    assert notifier._render_digest([item], "to@example.com") is not None


def test_bill_keyed_row_without_a_bill_join_invents_no_committee_or_document():
    """A drain unions row shapes; a status_changed row whose bill join is
    missing must not be reported as a document from a committee that does not
    exist. Say only what the row carries."""
    item = notifier._digest_item(
        types.SimpleNamespace(
            event_type="status_changed", payload={"new_disposition": "enacted"}
        )
    )
    assert item["group"] == "Status changes"
    assert item["detail_lines"] == []
    assert item["links"] == []
    assert item["headline"] == "Status changed"
    _, _, text_body = notifier._render_digest([item], "to@example.com")
    assert "Committee" not in text_body
    assert "a document" not in text_body


def test_group_outside_the_order_tuple_still_renders(monkeypatch):
    """An unlisted group falls to the end of the email rather than vanishing
    while the subject still counts its items."""
    monkeypatch.setitem(notifier.DIGEST_GROUPS, "status_changed", "Brand new group")
    items = [
        notifier._digest_item(_bill_row("status_changed")),
        notifier._digest_item(_bill_row("vote_recorded")),
    ]
    subject, html, text_body = notifier._render_digest(items, "to@example.com")
    assert subject == "2 changes"
    # Both items are in the one email, and the mapped group still leads.
    assert "HB1234: Updated" in text_body and "HB1234: Updated" in html
    assert text_body.index("HB1234: House vote recorded") < text_body.index(
        "HB1234: Updated"
    )


# ── Review-pass hardening ──────────────────────────────────────────────────


def test_vote_with_no_tally_says_vote_recorded_not_none_none():
    """A payload holding JSONB null for either side has no tally to report.
    "Vote None-None" and an invented "0-0" both state a count the substrate
    never gave; the tally simply drops out of the wording."""
    for payload in ({"yeas": None, "nays": 3}, {"yeas": 5}, {"yeas": "many", "nays": 1}):
        item = notifier._digest_item(_bill_row("vote_recorded", payload=payload))
        assert item["headline"] == "HB1234: House vote recorded", payload
        assert "None" not in item["headline"]
        assert "0-0" not in item["headline"]
    # A real tally still reads as one, and a legitimate shutout is not dropped.
    item = notifier._digest_item(_bill_row("vote_recorded", payload={"yeas": 0, "nays": 12}))
    assert item["headline"] == "HB1234: House vote 0-12"


def test_non_object_payload_does_not_raise():
    """JSONB holds whatever was written into it. A truthy non-object payload
    survives `payload or {}` and would raise on the first `.get`, costing the
    row its delivery for a reason no reader could act on."""
    for bad in ([1, 2], "a string", 7):
        item = notifier._digest_item(_bill_row("status_changed", payload=bad))
        assert item["group"] == "Status changes"
        assert item["headline"] == "HB1234: Updated"


def test_item_with_no_links_emits_no_empty_anchor():
    """A row we could derive no link for renders its headline as plain text
    rather than an anchor pointing nowhere."""
    item = notifier._digest_item(
        types.SimpleNamespace(event_type="status_changed", payload={})
    )
    assert item["links"] == []
    _, html, _ = notifier._render_digest([item], "to@example.com")
    assert 'href=""' not in html
    assert "Status changed" in html
    # The only anchors left in the email are the three in the footer.
    assert html.count("<a ") == 3


def test_normalize_reads_the_rows_own_event_type():
    """The dispatch seam must take the wording branch from the ROW, not from a
    hard-coded type. Both digest queries select `e.event_type` today and filter
    to topic_match, so a hard-code would be invisible until story 3.3's drain
    fed this same function a mixed batch — where every vote and status change
    would render, and group, as a watch-term match."""
    item = notifier._normalize_or_skip(
        _bill_row("vote_recorded", payload={"chamber": "S", "yeas": 21, "nays": 12})
    )
    assert item["event_type"] == "vote_recorded"
    assert item["group"] == "Votes"
    assert item["headline"] == "HB1234: Senate vote 21-12"

    # A row carrying no type at all still normalizes as the pass it belongs to.
    typeless = notifier._normalize_or_skip(
        types.SimpleNamespace(payload={"matched_terms": ["tax"]}, bill_number="HB1234")
    )
    assert typeless["event_type"] == "topic_match"
    assert typeless["group"] == "Watch-term matches"


def test_normalize_skips_an_unrenderable_row_instead_of_raising():
    """One bad row costs its own delivery, not the whole poll: the per-event
    passes have already sent real email on this transaction."""
    class Exploding:
        event_type = "status_changed"
        id = 42

        @property
        def payload(self):
            raise RuntimeError("bad row")

    assert notifier._normalize_or_skip(Exploding()) is None


# ── Collapsing duplicate rows ──────────────────────────────────────────────
# The outbox writes one alert_events row per (subscription, match), so one
# meeting routinely arrives here as several rows. On 2026-08-05 a production
# digest rendered ONE meeting six times and told the reader 40 things had
# changed when about 8 had.


def _agenda_row(etype: str, hours_out: float, terms=None, committee="ENERGY - JOINT",
                pdf="https://arkleg.example/agenda.pdf"):
    payload = {
        "committee_name": committee,
        "meeting_date": _hours_out(hours_out),
        "location": "Room A, MAC",
    }
    if terms is not None:
        payload["matched_terms"] = terms
    if pdf:
        payload["agenda_pdf_url"] = pdf
    return notifier._digest_item(_payload_row(etype, payload))


def test_six_rows_for_one_meeting_render_as_one_item():
    """The 2026-08-05 sample, reproduced: two `agenda_published` rows and four
    `agenda_revised` rows for the same committee at the same instant. One
    meeting, so one item and one count."""
    items = [
        _agenda_row("agenda_published", 22, terms=["energy"]),
        _agenda_row("agenda_published", 22, terms=["solar"]),
        *[_agenda_row("agenda_revised", 22, terms=["grid"]) for _ in range(4)],
    ]
    subject, html, text_body = notifier._render_digest(items, "to@example.com")

    assert len(notifier._collapse_duplicates(items)) == 1
    # The revision outranks the posting, and it is said once.
    assert text_body.count("ENERGY - JOINT: agenda revised") == 1
    assert "agenda posted" not in text_body
    assert sum("ENERGY - JOINT" in h.get_text() for h in BeautifulSoup(html, "html.parser").find_all("h3")) == 1
    # The subject counts the meeting once, not six times.
    assert subject == "1 in the next 48 hours"


def test_collapsing_unions_the_matched_terms_instead_of_dropping_them():
    """"Why did I get this" is the trust requirement. A collapse that kept one
    row's terms would quietly tell the reader the wrong reason."""
    items = [
        _agenda_row("agenda_published", 22, terms=["energy"]),
        _agenda_row("agenda_revised", 22, terms=["grid", "energy"]),
        _agenda_row("agenda_revised", 22, terms=["solar"]),
    ]
    collapsed = notifier._collapse_duplicates(items)
    assert len(collapsed) == 1
    assert collapsed[0]["terms"] == ["energy", "grid", "solar"]
    _, _, text_body = notifier._render_digest(items, "to@example.com")
    assert "Matched terms: energy, grid, solar" in text_body
    assert text_body.count("Matched terms") == 1


def test_bill_rows_from_several_subscriptions_collapse_and_union_terms():
    """Bill-keyed rows have the same duplication path (one row per matching
    subscription), and a watch-term match carries its terms in the HEADLINE, so
    the merged item's headline has to be restated over the union."""
    items = [
        notifier._digest_item(_bill_row("topic_match", payload={"matched_terms": ["ai"]})),
        notifier._digest_item(
            _bill_row("topic_match", payload={"matched_terms": ["flock"]})
        ),
    ]
    collapsed = notifier._collapse_duplicates(items)
    assert len(collapsed) == 1
    assert collapsed[0]["headline"] == "HB1234: new filing matching “ai”, “flock”"
    _, _, text_body = notifier._render_digest(items, "to@example.com")
    assert text_body.count("HB1234") == 3  # subject + the one item

    # Two rows for the same bill saying the same thing are one item too.
    same = [notifier._digest_item(_bill_row("vote_recorded", payload={"yeas": 5, "nays": 1}))
            for _ in range(3)]
    assert len(notifier._collapse_duplicates(same)) == 1


def _doc_item(etype: str, label: str, meeting: str = _MEETING, committee="JUDICIARY - SENATE",
              url: str | None = None, terms=None):
    payload = {
        "committee_name": committee,
        "meeting_date": meeting,
        "document_label": label,
        "document_url": f"https://arkleg.example/{label}.pdf" if url is None else url,
    }
    if terms is not None:
        payload["matched_terms"] = terms
    return notifier._digest_item(_payload_row(etype, payload))


def test_one_hearings_exhibits_are_one_item_not_four():
    """Four exhibits posted for one hearing produced four rows that each said
    "a document was posted", all with the same time. That is one event."""
    items = [
        _doc_item("document_added", label)
        for label in ("EXHIBIT C1", "EXHIBIT C2", "EXHIBIT C4", "EXHIBIT C5")
    ]
    collapsed = notifier._collapse_duplicates(items)
    assert len(collapsed) == 1
    assert collapsed[0]["headline"] == (
        "4 new documents posted for JUDICIARY - SENATE (hearing Tue Aug 4 · 9:00 AM CT)"
    )
    # Every document keeps its own name and its own link. Nothing to click is
    # lost to the merge, only the repetition.
    assert collapsed[0]["links"] == [
        (label, f"https://arkleg.example/{label}.pdf")
        for label in ("EXHIBIT C1", "EXHIBIT C2", "EXHIBIT C4", "EXHIBIT C5")
    ]
    # One row, whether it is a routine line or the expanded block. Expanded,
    # every document is listed under it with its own link.
    _, _, routine_text = notifier._render_digest(items, "to@example.com")
    assert routine_text.count("new documents posted") == 1

    soon = [
        _doc_item("document_added", label, meeting=_hours_out(20))
        for label in ("EXHIBIT C1", "EXHIBIT C2", "EXHIBIT C4", "EXHIBIT C5")
    ]
    _, html, text_body = notifier._render_digest(soon, "to@example.com")
    for label in ("EXHIBIT C1", "EXHIBIT C2", "EXHIBIT C4", "EXHIBIT C5"):
        assert f"{label}: https://arkleg.example/{label}.pdf" in text_body
    assert text_body.count("new documents posted") == 1
    assert sum("JUDICIARY - SENATE" in h.get_text() for h in BeautifulSoup(html, "html.parser").find_all("h3")) == 1


def test_a_long_document_set_lists_a_few_and_counts_the_rest():
    items = [
        _doc_item("document_added", f"EXHIBIT {i}", meeting=_hours_out(20))
        for i in range(9)
    ]
    collapsed = notifier._collapse_duplicates(items)
    assert len(collapsed) == 1
    assert collapsed[0]["headline"].startswith("9 new documents posted")
    assert len(collapsed[0]["links"]) == notifier._DIGEST_MAX_DOCUMENTS
    _, _, text_body = notifier._render_digest(items, "to@example.com")
    assert "and 4 more" in text_body


def test_document_sourced_matches_collapse_per_meeting_too():
    items = [
        _doc_item("topic_match", "EXHIBIT C1", terms=["grid"]),
        _doc_item("topic_match", "EXHIBIT C2", terms=["energy"]),
    ]
    collapsed = notifier._collapse_duplicates(items)
    assert len(collapsed) == 1
    assert collapsed[0]["headline"] == (
        "2 hearing documents match “grid”, “energy”: JUDICIARY - SENATE "
        "(hearing Tue Aug 4 · 9:00 AM CT)"
    )


def test_genuinely_different_things_are_never_collapsed():
    """Same committee, two meetings. Same meeting, two documents. Same bill,
    two kinds of news. All of these are separate items."""
    two_meetings = [_agenda_row("agenda_revised", 22), _agenda_row("agenda_revised", 30)]
    assert len(notifier._collapse_duplicates(two_meetings)) == 2

    # Two documents on DIFFERENT meetings stay apart (documents on the SAME
    # meeting are one item, see the exhibits test below).
    two_meetings_docs = [
        _doc_item("document_added", "Handout A", meeting=_MEETING),
        _doc_item("document_added", "Handout B", meeting="2026-08-19T14:00:00+00:00"),
    ]
    assert len(notifier._collapse_duplicates(two_meetings_docs)) == 2

    # Adding a document and removing one are opposite news, never merged.
    added_and_removed = [
        _doc_item("document_added", "Handout A"),
        _doc_item("document_removed", "Handout A"),
    ]
    assert len(notifier._collapse_duplicates(added_and_removed)) == 2

    two_kinds = [
        notifier._digest_item(_bill_row("status_changed", payload={"new_disposition": "enacted"})),
        notifier._digest_item(_bill_row("vote_recorded", payload={"yeas": 5, "nays": 1})),
    ]
    assert len(notifier._collapse_duplicates(two_kinds)) == 2

    # A row carrying nothing identifying is shown, not merged into a stranger.
    anonymous = [
        notifier._digest_item(types.SimpleNamespace(event_type="status_changed", payload={}))
        for _ in range(2)
    ]
    assert all(item["dedupe_key"] is None for item in anonymous)
    assert len(notifier._collapse_duplicates(anonymous)) == 2


def test_a_collapse_keeps_a_link_and_the_earliest_meeting_time():
    """Nothing a reader could act on is lost to a merge: if one duplicate row
    carried the agenda PDF and the surviving one did not, the link survives."""
    linkless = _agenda_row("agenda_revised", 22, pdf=None)
    linked = _agenda_row("agenda_published", 22)
    collapsed = notifier._collapse_duplicates([linkless, linked])
    assert len(collapsed) == 1
    assert collapsed[0]["event_type"] == "agenda_revised"
    assert collapsed[0]["links"] == [
        ("View the agenda PDF", "https://arkleg.example/agenda.pdf")
    ]

    # A `meeting_id` keys the collapse when the emitter wrote one, and the
    # earliest of the two times is the one the reader is held to.
    def with_id(hours_out):
        return notifier._digest_item(
            _payload_row(
                "agenda_revised",
                {
                    "committee_name": "ENERGY - JOINT",
                    "meeting_id": "abc-123",
                    "meeting_date": _hours_out(hours_out),
                },
            )
        )

    merged = notifier._collapse_duplicates([with_id(30), with_id(22)])
    assert len(merged) == 1
    assert merged[0]["meeting_at"] == merged[0]["date_at"]
    assert merged[0]["meeting_at"].isoformat() == _hours_out(22)


def test_the_subject_counts_deduped_items_not_rows():
    """The defect this whole pass exists for: "40 things moved. 6 need you
    today." was 40 outbox rows and about 8 distinct changes."""
    items = [
        *[_agenda_row("agenda_revised", 22) for _ in range(6)],
        *[_agenda_row("agenda_published", 200, committee="CITY, COUNTY & LOCAL")
          for _ in range(3)],
        notifier._digest_item(_bill_row("status_changed", payload={"new_disposition": "enacted"})),
    ]
    subject = notifier._render_digest(items, "to@example.com")[0]
    assert subject == "1 in the next 48 hours, 2 other changes"


# ── Urgency: the redesign's hierarchy ──────────────────────────────────────


def _agenda_item(hours_out: float, committee: str = "House Public Health"):
    """An agenda row for a meeting `hours_out` from the frozen now."""
    return notifier._digest_item(
        _payload_row(
            "agenda_revised",
            {
                "committee_name": committee,
                "meeting_date": _hours_out(hours_out),
                "location": "Room 130",
                "agenda_pdf_url": "https://arkleg.example/agenda.pdf",
            },
        )
    )


@pytest.mark.parametrize("hours_out", [0.5, 10, 24, 47.9])
def test_meeting_inside_48h_leads_the_digest(hours_out):
    """The one thing the old digest could not say: this one is close."""
    item = _agenda_item(hours_out)
    assert item["meeting_at"] is not None
    _, html, text_body = notifier._render_digest([item, _agenda_item(hours_out + 0.01)], "to@example.com")
    assert notifier.DIGEST_SECTION_URGENT in text_body
    assert notifier.DIGEST_SECTION_URGENT in html
    assert notifier.DIGEST_SECTION_ROUTINE not in text_body


@pytest.mark.parametrize("hours_out", [48.1, 72, 24 * 9])
def test_meeting_outside_48h_is_a_routine_row(hours_out):
    item = _agenda_item(hours_out)
    _, html, text_body = notifier._render_digest([item, _agenda_item(hours_out + 0.01)], "to@example.com")
    assert notifier.DIGEST_SECTION_URGENT not in text_body
    assert notifier.DIGEST_SECTION_URGENT not in html
    assert notifier.DIGEST_SECTION_ROUTINE in text_body


def test_meeting_already_past_is_never_urgent():
    """"Needs you today" has to mean something you can still act on. A hearing
    that already happened is a routine row, not the lead."""
    item = _agenda_item(-2)
    _, _, text_body = notifier._render_digest([item], "to@example.com")
    assert notifier.DIGEST_SECTION_URGENT not in text_body


def test_item_with_no_meeting_at_all_is_never_urgent():
    item = notifier._digest_item(_bill_row("status_changed"))
    assert item["meeting_at"] is None
    _, _, text_body = notifier._render_digest([item], "to@example.com")
    assert notifier.DIGEST_SECTION_URGENT not in text_body


def test_unparseable_meeting_date_does_not_promote_a_row_on_a_guess():
    item = notifier._digest_item(
        _payload_row("agenda_revised", {"committee_name": "X", "meeting_date": "soonish"})
    )
    assert item["meeting_at"] is None
    _, _, text_body = notifier._render_digest([item], "to@example.com")
    assert notifier.DIGEST_SECTION_URGENT not in text_body


def test_urgent_items_are_ordered_soonest_first():
    later = _agenda_item(40, committee="Senate Judiciary")
    sooner = _agenda_item(3, committee="Joint Budget")
    _, _, text_body = notifier._render_digest([later, sooner], "to@example.com")
    assert text_body.index("Joint Budget") < text_body.index("Senate Judiciary")


def test_urgent_block_keeps_the_full_treatment_and_routine_rows_do_not():
    """Provenance is demoted, not removed: it stays inline where you have to
    act today and moves behind the source link everywhere else."""
    urgent = notifier._digest_item(
        _bill_row("hearing_scheduled", payload={"meeting_date": _hours_out(20)})
    )
    routine = notifier._digest_item(
        _bill_row("status_changed", bill_number="SB240", payload={"new_disposition": "enacted"})
    )
    _, html, text_body = notifier._render_digest([urgent, routine], "to@example.com")

    # The urgent item says when, in relative terms, and quotes ArkLeg verbatim.
    assert "Tomorrow, 3:00 AM CT" in text_body
    assert "Latest action: READ FIRST TIME" in text_body
    assert "An act concerning water rights" in text_body
    # It also keeps BOTH links; the routine row keeps only the source link.
    assert "Open in StateGov: https://floor.stategov.io/bills/HB1234?session=2025R" in text_body
    assert "Open in StateGov: https://floor.stategov.io/bills/SB240?session=2025R" in text_body
    assert "SB240: Enacted (Jul 30)" in text_body
    # One card, not two. The routine row is a line.
    assert html.count('class="sg-card"') == 1


def test_urgent_row_states_each_fact_once():
    """The urgent block says the time in its own words, so neither the headline
    nor a labelled "When:" line repeats it, and the committee is named once
    rather than in the headline AND a "Committee:" line under it."""
    item = _agenda_item(20)
    _, _, text_body = notifier._render_digest([item], "to@example.com")
    assert "Tomorrow, 3:00 AM CT · Room 130" in text_body
    assert "When:" not in text_body
    assert "Committee:" not in text_body
    # Named once in the body, by the headline, which keeps the "what changed"
    # it carries. (The subject line is the body's first line and names it too.)
    body = text_body.split("\n", 1)[1]
    assert "House Public Health: agenda revised" in body
    assert body.count("House Public Health") == 1
    # And the headline no longer repeats the absolute meeting time.
    assert "agenda revised for" not in text_body


def test_a_routine_row_states_its_date_once():
    """An agenda headline already carries the meeting date and time, so the
    row's date column would be a third copy of it on the same line."""
    _, _, text_body = notifier._render_digest([_agenda_item(24 * 9)], "to@example.com")
    assert "agenda revised for Fri Aug 14 · 7:00 AM CT" in text_body
    assert "(Aug 14)" not in text_body
    # A bill action's date is nowhere in its headline, so that column stays.
    _, _, bill_text = notifier._render_digest(
        [notifier._digest_item(_bill_row("status_changed"))], "to@example.com"
    )
    assert "HB1234: Updated (Jul 30)" in bill_text


# ── Subject and preheader ──────────────────────────────────────────────────


def test_subject_counts_first_and_stays_short():
    """Counts, not substrate text. The window count leads because that is the
    reason to open the email now; the rest is a remainder. Specifics live in
    the preheader, which has room for them."""
    urgent = _agenda_item(6)
    routine = [
        notifier._digest_item(_bill_row("status_changed", bill_number=num))
        for num in ("HB1234", "SB240")
    ]

    # One item, nothing urgent.
    assert notifier._render_digest(routine[:1], "to@example.com")[0] == "HB1234: Updated · An act concerning water rights"
    assert notifier._render_digest(routine, "to@example.com")[0] == "2 changes"
    # One item, and it is inside the window.
    assert (
        notifier._render_digest([urgent], "to@example.com")[0]
        == "1 in the next 48 hours"
    )
    # All urgent: no remainder clause at all.
    assert (
        notifier._render_digest(
            [urgent, _agenda_item(9, committee="Senate Judiciary")], "to@example.com"
        )[0]
        == "2 in the next 48 hours"
    )
    # Mixed, singular and plural remainders.
    assert (
        notifier._render_digest([urgent, routine[0]], "to@example.com")[0]
        == "1 in the next 48 hours, 1 other change"
    )
    assert (
        notifier._render_digest([urgent, *routine], "to@example.com")[0]
        == "1 in the next 48 hours, 2 other changes"
    )


def test_no_subject_is_ever_long_or_malformed():
    """A subject built out of substrate text had no length bound and truncated
    into `matches “infrastructure”, “workforce”....` — an ellipsis followed by
    a period, and no information. Counts cannot do that."""
    long_name = "ALZHEIMER'S DISEASE AND DEMENTIA ADVISORY COUNCIL"
    batches = [
        [_agenda_item(6, committee=long_name)],
        [_agenda_item(6, committee=long_name), notifier._digest_item(_bill_row("status_changed"))],
        [_agenda_item(1 + i, committee=f"Committee {i}") for i in range(9)],
        _many_routine(40),
    ]
    for batch in batches:
        subject = notifier._render_digest(batch, "to@example.com")[0]
        assert len(subject) <= 45, subject
        assert "..." not in subject and "…" not in subject
        assert "“" not in subject


def test_an_urgent_watch_term_match_drops_the_legacy_topic_subject():
    """The all-topic_match batch keeps its shipped wording only while nothing
    in it is urgent. When one match hangs on a hearing tomorrow, the urgency is
    the news and the subject has to say so."""
    quiet = notifier._digest_item(_bill_row("topic_match", payload={"matched_terms": ["tax"]}))
    assert notifier._render_digest([quiet], "to@example.com")[0] == (
        "HB1234: new filing matching “tax” · An act concerning water rights"
    )

    urgent = notifier._digest_item(
        _payload_row(
            "topic_match",
            {
                "committee_name": "House Public Health",
                "document_label": "Handout A",
                "document_url": "https://arkleg.example/doc.pdf",
                "matched_terms": ["opioid"],
                "meeting_date": _hours_out(5),
            },
        )
    )
    assert notifier._render_digest([quiet, urgent], "to@example.com")[0] == (
        "1 in the next 48 hours, 1 other change"
    )


def _preheader(html: str) -> str:
    return re.search(r'mso-hide:all;">(.*?)(?:&#847;|</div>)', html).group(1)


def test_the_preheader_carries_the_specifics_the_subject_leaves_out():
    """The subject is counts only, so the preview line is where the substrate
    text goes: the top item in its own words, plus when and where."""
    routine = notifier._digest_item(_bill_row("status_changed"))
    urgent = _agenda_item(20)
    subject, html, _ = notifier._render_digest([routine, urgent], "to@example.com")

    assert subject == "1 in the next 48 hours, 1 other change"
    assert _preheader(html) == (
        "House Public Health: agenda revised · Tomorrow, 3:00 AM CT · Room 130"
    )

    # No meeting to describe: the headline alone.
    _, html_quiet, _ = notifier._render_digest([routine], "to@example.com")
    assert _preheader(html_quiet) == "HB1234: Updated"


# ── HTML/text lockstep, scaffold, compliance ───────────────────────────────


def _mixed_batch():
    return [
        _agenda_item(20),
        notifier._digest_item(
            _bill_row("status_changed", payload={"new_disposition": "enacted"})
        ),
        notifier._digest_item(
            _bill_row("vote_recorded", bill_number="SB240", payload={"yeas": 21, "nays": 12})
        ),
        notifier._digest_item(_bill_row("topic_match", payload={"matched_terms": ["a&b"]})),
        notifier._digest_item(
            _payload_row(
                "document_added",
                {
                    "committee_name": "Judiciary",
                    "document_label": "Handout A",
                    "document_url": "https://arkleg.example/doc.pdf",
                },
            )
        ),
    ]


def test_text_body_carries_the_same_content_as_the_html():
    """Every renderer emits both bodies, and the text one is not a second-class
    citizen: same sections, same headlines, same URLs. A redesign that improved
    the HTML and let the text rot would be a regression for exactly the
    recipients least able to work around it."""
    items = _mixed_batch()
    _subject, html, text_body = notifier._render_digest(items, "to@example.com")

    assert text_body.startswith("StateGov alerts")
    for section in (
        notifier.DIGEST_SECTION_URGENT,
        notifier.DIGEST_SECTION_ROUTINE,
        notifier.DIGEST_SECTION_TOPICS,
    ):
        assert section in text_body and section in html
    for item in items:
        # An expanded item drops the meeting time from its headline because the
        # line below states it; both bodies do that identically.
        expected = (
            notifier._display_headline(item, urgent=notifier._is_urgent(item, _NOW))
        )
        assert expected in text_body
        assert notifier._esc(expected) in html

    # Same URL set in both bodies, hrefs unescaped back to their raw form.
    html_urls = {
        u.replace("&amp;", "&") for u in re.findall(r'href="([^"]+)"', html)
    }
    text_urls = set(re.findall(r"https?://\S+", text_body))
    assert html_urls == text_urls


def test_footer_keeps_unsubscribe_and_preferences_in_both_bodies():
    """Story 3.4's compliance surface is not something a design pass may
    quietly drop."""
    _, html, text_body = notifier._render_digest(_mixed_batch(), "to@example.com")
    for body in (html, text_body):
        assert "Unsubscribe" in body
        assert "Change what you get" in body
        assert "Manage tracking" in body
    assert f"Unsubscribe: {notifier.unsubscribe_url('to@example.com')}" in text_body
    assert f"Change what you get: {notifier.preferences_url('to@example.com')}" in text_body
    assert notifier.unsubscribe_url("to@example.com") in html


def test_sections_are_real_headings_so_the_email_has_an_outline():
    """`NEEDS YOU TODAY` and its siblings were styled table cells, so the
    document had no headings at all and a screen reader could not navigate it.
    They are `<h2>`s now, under one `<h1>`, inside the same table scaffold."""
    _, html, _ = notifier._render_digest(_mixed_batch(), "to@example.com")
    assert html.count("<h1") == 1
    assert ">StateGov</h1>" in html
    for section in (
        notifier.DIGEST_SECTION_URGENT,
        notifier.DIGEST_SECTION_ROUTINE,
        notifier.DIGEST_SECTION_TOPICS,
    ):
        assert f"{section}</h2>" in html
    # Still the Outlook-safe scaffold: headings live inside table cells with
    # their margins zeroed inline.
    assert "<td style=\"padding:18px 0 10px;\"><h2" in html
    assert html.count("<h2") == 3


def _many_routine(n: int) -> list[dict]:
    return [
        notifier._digest_item(
            _bill_row("status_changed", bill_number=f"HB{1000 + i}",
                      payload={"new_disposition": "enacted"})
        )
        for i in range(n)
    ]


def test_a_capped_section_says_how_many_it_is_holding_back():
    """40 items rendered 40KB with no ceiling, and Gmail clips at 102KB, which
    would put the unsubscribe footer below the cut. The cap is the durable fix
    and it owes the reader a count."""
    items = _many_routine(40)
    subject, html, text_body = notifier._render_digest(items, "to@example.com")

    assert text_body.count("• HB") == notifier._DIGEST_MAX_ITEMS
    assert "and 15 more" in text_body
    assert "and 15 more" in html
    # The subject still counts every distinct change, so the cap can never make
    # the email understate what happened.
    assert subject == "40 changes"


def test_the_urgent_block_has_its_own_cap_and_the_rest_still_renders():
    urgent = [
        _agenda_row("agenda_revised", 1 + i, committee=f"Committee {i}")
        for i in range(15)
    ]
    _, html, text_body = notifier._render_digest(urgent + _many_routine(3), "to@example.com")

    assert html.count('class="sg-card"') == 1
    assert html.count('class="sg-support"') == notifier._DIGEST_MAX_URGENT - 1
    assert "and 5 more" in text_body
    # The routine section is not starved by the urgent overflow.
    assert notifier.DIGEST_SECTION_ROUTINE in text_body
    assert text_body.count("• HB") == 3


def test_a_huge_batch_stays_far_under_the_gmail_clip_and_keeps_the_footer():
    """The footer carries unsubscribe and preferences. It may never be the
    thing that falls below "View entire message"."""
    _, html, text_body = notifier._render_digest(_many_routine(400), "to@example.com")
    assert len(html.encode()) < 60_000  # Gmail clips at 102,400
    for body in (html, text_body):
        assert "Unsubscribe" in body
        assert "Change what you get" in body
    # And the footer is last, not buried mid-list.
    assert text_body.rstrip().endswith(notifier.unsubscribe_url("to@example.com"))


def test_scaffold_is_table_based_light_only_and_width_bounded():
    """Outlook on Windows ignores max-width on a div, so the shell is a table
    with a real width attribute. Light mode is explicit even when the reader
    prefers dark mode, per Tal's readability request."""
    _, html, _ = notifier._render_digest(_mixed_batch(), "to@example.com")
    assert "<table role=\"presentation\"" in html
    assert 'width="600"' in html
    assert '<!--[if mso]><table role="presentation" width="600"' in html
    assert "prefers-color-scheme: dark" not in html
    assert "color-scheme: only light" in html
    assert 'name="color-scheme" content="light"' in html
    assert 'name="supported-color-schemes" content="light"' in html
    # Owned brand colors, explicit reading surface, and fluid table fallback.
    assert "background-color:#F1F1F4" in html
    assert "background-color:#FFFFFF" in html
    assert "color:#14161A" in html
    assert "background-color:#8B3A1E" in html
    assert 'src="https://stategov.io/apple-touch-icon.png"' in html
    assert "width:100%;max-width:600px" in html
    assert "@media only screen and (max-width: 600px)" in html



def test_single_alert_has_one_clear_record_action_without_redundant_preamble():
    item = notifier._digest_item(_bill_row("status_changed", payload={"new_disposition": "enacted"}))
    _, html, plain = notifier._render_digest([item], "to@example.com")
    assert "What changed" not in html and "What changed" not in plain
    assert "1 change" not in html
    assert 'aria-label="HB1234: Enacted"' in html
    assert "ALSO CHANGED" not in html
    assert html.count("mso-padding-alt:14px 20px") == 1
    assert ">Open HB1234</a>" in html
    assert "Verify on ArkLeg" in html
    assert "Unsubscribe" in html


def test_removed_agenda_time_is_explicit_in_both_parts():
    item = notifier._digest_item(_bill_row("agenda_changed", payload={
        "change": "removed", "meeting_date": _hours_out(20), "location": "Room 130"
    }))
    _, html, plain = notifier._render_digest([item], "to@example.com")
    for body in (html, plain):
        assert "Agenda time: Tomorrow, 3:00 AM CT" in body
        assert "Removed from agenda" in body


def test_action_timestamp_is_not_repeated_as_a_second_short_date():
    item = notifier._digest_item(_bill_row("important_action", payload={
        "label": "Referred to House Judiciary",
        "action_description": "Referred to House Judiciary.",
        "action_date": "2026-08-05T12:00:00Z"
    }))
    assert item["action_ts"] in item["context_lines"]
    assert notifier._routine_date(item) == ""
    _, html, plain = notifier._render_digest([item], "to@example.com")
    assert item["action_ts"] in html and item["action_ts"] in plain


def test_keyword_display_retains_every_merged_term_in_both_parts():
    rows = [notifier._digest_item(_bill_row("topic_match", payload={"matched_terms": terms}))
            for terms in (["housing", "medicaid"], ["housing", "behavioral health"])]
    _, html, plain = notifier._render_digest(rows, "to@example.com")
    for body in (html, plain):
        assert "New filing matches your watch" in body
        assert "Matched terms: housing, medicaid, behavioral health" in body
    headings = BeautifulSoup(html, "html.parser").find_all("h3")
    assert len(headings) == 1
    assert headings[0]["aria-label"] == "HB1234: New filing matches your watch"


def test_meeting_tile_keeps_absolute_date_and_context_in_both_parts():
    item = notifier._digest_item(_bill_row("hearing_scheduled", payload={
        "meeting_date": "2026-08-06T14:00:00Z",
        "committee_name": "House Public Health", "location": "Room 130",
    }))
    _, html, plain = notifier._render_digest([item], "to@example.com")
    tile = BeautifulSoup(html, "html.parser").select_one(".sg-time")
    assert tile is not None
    assert tile.get_text(" ", strip=True) == (
        "AUG 6 2026 House Public Health Tomorrow, 9:00 AM CT Room 130"
    )
    assert "Thu, Aug 6, 2026" in plain
    for fact in ("House Public Health", "Tomorrow, 9:00 AM CT", "Room 130"):
        assert fact in html and fact in plain


def test_blocked_brand_image_does_not_hide_identity_or_bill_facts():
    item = notifier._digest_item(_bill_row("status_changed", payload={"new_disposition": "enacted"}))
    _, html, _ = notifier._render_digest([item], "to@example.com")
    document = BeautifulSoup(html, "html.parser")
    for image in document.find_all("img"):
        image.decompose()
    visible = document.get_text(" ", strip=True)
    for expected in ("StateGov", "HB1234", "Enacted", "An act concerning water rights", "Open HB1234", "Unsubscribe"):
        assert expected in visible


def test_missing_meeting_time_never_creates_a_calendar_tile():
    item = notifier._digest_item(_bill_row("hearing_scheduled", payload={}))
    _, html, plain = notifier._render_digest([item], "to@example.com")
    assert BeautifulSoup(html, "html.parser").select_one(".sg-time") is None
    assert "Tomorrow" not in plain


def test_triggering_action_is_not_quoted_twice_in_urgent_plain_text():
    item = notifier._digest_item(_bill_row("important_action", payload={
        "label": "Referred to House Judiciary",
        "action_description": "Re-referred to the House Committee on Judiciary.",
        "action_date": "2026-08-05T12:00:00Z", "meeting_date": _hours_out(20),
    }))
    _, html, plain = notifier._render_digest([item], "to@example.com")
    for body in (html, plain):
        assert "What happened: Re-referred to the House Committee on Judiciary." in body
        assert "Latest action:" not in body
