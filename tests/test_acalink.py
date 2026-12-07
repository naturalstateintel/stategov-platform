"""Unit tests for acalink: bill->code parser, annotation stripper, RTF fallback,
and end-to-end code-context resolution. Pure logic, no DB.

Fixtures are minimal but faithful to the real cic-code-ar HTML structure and the
real public-domain RTF structure (verified against title.01 / title.26 r78).
"""

from __future__ import annotations

import pytest

from legtrack_platform.acalink.client import ArkansasCodeCorpus
from legtrack_platform.acalink.code_diff import compute_code_diff, extract_subdivision
from legtrack_platform.acalink.corpus import parse_title_html, parse_title_rtf
from legtrack_platform.acalink.parser import parse_code_refs
from legtrack_platform.acalink.resolve import build_code_context

# --- real bill text shape: pypdf output with header noise + trailing line numbers ---
BILL_REPEAL_AND_AMEND = """
*JLL272* 03/17/2025 9:20:35 AM JLL272
State of Arkansas
95th General Assembly  A Bill   1
Regular Session, 2025   SENATE BILL 482  2
 SECTION 1.  Arkansas Code § 6-18-227 is repealed. 27
 SECTION 2.  Arkansas Code § 6-18-316(a), concerning transfers on 27
petition of a student, is amended to read as 28
follows: 29
 (a) A student may transfer with cross-reference to § 6-18-206 [repealed]. 30
 SECTION 3.  Arkansas Code Title 14, Chapter 88, Subchapter 5, is 21
amended to add an additional section to read as follows: 22
 SECTION 4.  EFFECTIVE DATE. This act is effective on January 1, 2026. 23
"""


def test_parser_extracts_operations_and_citations():
    refs = parse_code_refs(BILL_REPEAL_AND_AMEND)
    by_section = {r.section_no: r for r in refs}

    assert by_section[1].operation == "repeal"
    assert by_section[1].citation == "6-18-227"

    # verb split across a line-number break ("amended to read as\n28 follows") must still classify
    assert by_section[2].operation == "amend"
    assert by_section[2].citation == "6-18-316"
    assert by_section[2].subdivision == "(a)"

    # prose Title/Chapter/Subchapter add => creates new law
    assert by_section[3].operation == "add_section"
    assert by_section[3].form == "prose"
    assert by_section[3].citation == "T14-C88-SC5"

    # the EFFECTIVE DATE section is not a code reference
    assert by_section[4].operation == "no_code_ref"


def test_parser_leading_cite_rule_skips_body_crossref():
    # section 2's body mentions § 6-18-206; the amended target is the FIRST cite.
    refs = parse_code_refs(BILL_REPEAL_AND_AMEND)
    cites = {r.citation for r in refs if r.citation}
    assert "6-18-316" in cites
    assert "6-18-206" not in cites  # a body cross-reference, never the target


def test_parser_date_stamp_is_not_a_false_citation():
    # "03-17-2025" looks like Title-Chapter-Section but never follows "Arkansas Code"
    text = "*ABC* 03/17/2025 9:20:35 AM\n SECTION 1.  This act concerns nothing codified. 1"
    refs = parse_code_refs(text)
    assert all(r.citation is None for r in refs)


# --- HTML fixture faithful to cic-code-ar structure ---
HTML_T1 = """<html><body><main>
<div>
  <h3 id="t01c02s1-2-113"><b>1-2-113. Designation and citation of Code.</b></h3>
  <ol type="a"><li>This codification of the laws of Arkansas shall constitute and be known as the "Arkansas Code of 1987 Annotated".</li></ol>
  <p><b>History.</b> Acts 1987, No. 267, &sect; 1.</p>
  <div>
    <h4>Case Notes</h4>
    <h4>Constitutionality.</h4>
    <p>Copyrighted case-note commentary that must never be stored.</p>
  </div>
</div>
<div>
  <h3 id="t01c02s1-2-200"><b>1-2-200. [Repealed.]</b></h3>
  <p>Publisher's Notes. Former &sect; 1-2-200 was repealed by Acts 1999.</p>
</div>
</main></body></html>"""

# Title 26: HTML has only the heading + History (the transform dropped the body) -> stub
HTML_T26 = """<html><body><main>
<div>
  <h3 id="t26c52s26-52-302"><b>26-52-302. Additional taxes levied.</b></h3>
  <p><b>History.</b> Acts 1971, No. 214, &sect; 2; 2017, No. 141, &sect; 17.</p>
  <div><h4>Research References</h4><p>Copyrighted reference.</p></div>
</div>
</main></body></html>"""

# RTF fixture faithful to the original public-domain RTF: the section bookmark
# name gets glued to the heading ("26-52-30226-52-302. ..."), which the dertf
# de-glue must handle. The body is delimited by a literal "Text" marker.
RTF_T26 = (
    r"{\rtf1\ansi "
    r"26-52-302}{\b\fs24 26-52-302. Additional taxes levied. \par }\pard \s15 {\v\fs8 Text \par }\pard "
    r"(a)(1) In addition to the excise tax levied upon the gross proceeds, "
    r"there is levied an excise tax of one percent (1%) upon all taxable sales. \par "
    r"(b)(1) An additional excise tax of one-half of one percent (0.5%) is levied. \par "
    r"History. Acts 1971, No. 214; 2017, No. 141. \par }"
)


def test_html_strips_annotations_and_keeps_statute():
    secs = parse_title_html(HTML_T1)
    s = secs["1-2-113"]
    assert s.status == "active"
    assert "Arkansas Code of 1987 Annotated" in s.text  # statute kept
    assert "History" not in s.text  # annotation dropped
    assert "Case Notes" not in s.text
    assert "case-note commentary" not in s.text


def test_html_repealed_section_has_no_text():
    secs = parse_title_html(HTML_T1)
    s = secs["1-2-200"]
    assert s.status == "repealed"
    assert s.text == ""
    # the plain-text "Publisher's Notes." annotation must not leak
    assert "Publisher's Notes" not in s.text


def test_html_title26_section_is_a_stub():
    secs = parse_title_html(HTML_T26)
    s = secs["26-52-302"]
    assert s.status == "stub_no_text"
    assert not s.has_text


def test_rtf_recovers_title26_body_cleanly():
    secs = parse_title_rtf(RTF_T26, want={"26-52-302"})
    s = secs["26-52-302"]
    assert s.source == "rtf"
    assert s.has_text
    assert s.heading == "Additional taxes levied"  # captured from the RTF for the reader
    assert "one percent (1%)" in s.text
    assert "one-half of one percent" in s.text
    assert "History" not in s.text  # annotation boundary respected


# --- end-to-end resolution with an injected (offline) corpus ---
async def _fake_html(url: str) -> str | None:
    if "title.01" in url:
        return HTML_T1
    if "title.26" in url:
        return HTML_T26
    return None


async def _fake_rtf(url: str) -> str | None:
    if "title.26" in url:
        return RTF_T26
    return None


@pytest.fixture
def corpus() -> ArkansasCodeCorpus:
    return ArkansasCodeCorpus(fetch_html=_fake_html, fetch_rtf=_fake_rtf)


BILL_FOR_RESOLVE = """
 SECTION 1.  Arkansas Code § 1-2-113(a), concerning citation, is amended to read as follows: 1
 SECTION 2.  Arkansas Code § 26-52-302 is amended to read as follows: 2
 SECTION 3.  Arkansas Code § 9-99-999 is amended to read as follows: 3
 SECTION 4.  Arkansas Code Title 14, Chapter 88, Subchapter 5, is amended to add an additional section to read as follows: 4
"""


async def test_build_code_context_resolves_html_rtf_new_and_unavailable(corpus):
    blocks, meta = await build_code_context(BILL_FOR_RESOLVE, corpus)
    by_cite = {b.citation: b for b in blocks}

    # 1-2-113: resolved from HTML
    b1 = by_cite["1-2-113"]
    assert b1.ref_state == "resolved"
    assert b1.current_code_source == "html"
    assert b1.heading == "Designation and citation of Code."  # number stripped, caption only
    assert "Arkansas Code of 1987 Annotated" in b1.current_code_text
    assert b1.cite_token == "[cite:code:1-2-113]"
    assert b1.source_url and "lexisnexis" not in b1.source_url.lower()

    # 26-52-302: HTML stub -> recovered via RTF fallback
    b26 = by_cite["26-52-302"]
    assert b26.ref_state == "resolved"
    assert b26.current_code_source == "rtf"
    assert b26.heading == "Additional taxes levied"  # RTF heading captured for the reader
    assert "one percent (1%)" in b26.current_code_text

    # 9-99-999: not in the edition anywhere -> honest "unavailable", never fabricated
    b9 = by_cite["9-99-999"]
    assert b9.ref_state == "unavailable"
    assert b9.current_code_text is None

    # prose Title/Chapter/Subchapter add -> new law
    new_blocks = [b for b in blocks if b.ref_state == "creates_new"]
    assert len(new_blocks) == 1

    assert meta["resolved"] == 2
    assert meta["unavailable"] == 1
    assert meta["creates_new"] == 1


async def test_unavailable_block_text_is_never_fabricated(corpus):
    blocks, _meta = await build_code_context(
        " SECTION 1.  Arkansas Code § 9-99-999 is amended to read as follows: 1", corpus
    )
    assert all(b.current_code_text is None for b in blocks if b.ref_state == "unavailable")


# --- proposed-new-text capture + current-vs-proposed diff ---

# An amend that carries real proposed text (1987 -> 2025), then a repeal of the
# same section (a repeal never carries proposed text).
BILL_WITH_NEW_TEXT = (
    " SECTION 1.  Arkansas Code § 1-2-113 is amended to read as follows: "
    'This codification of the laws of Arkansas shall constitute and be known as '
    'the "Arkansas Code of 2025 Annotated". '
    " SECTION 2.  Arkansas Code § 1-2-113 is repealed. "
)


def test_parser_captures_proposed_new_text():
    by_section = {r.section_no: r for r in parse_code_refs(BILL_WITH_NEW_TEXT)}
    assert by_section[1].operation == "amend"
    assert by_section[1].bill_new_text and "2025 Annotated" in by_section[1].bill_new_text
    # a repeal carries no proposed text
    assert by_section[2].operation == "repeal"
    assert by_section[2].bill_new_text is None


def test_compute_diff_highlights_small_change():
    cd = compute_code_diff("the quick brown fox jumps", "the quick red fox jumps")
    assert cd is not None
    assert cd.mode == "highlight"
    assert cd.added_words == 1 and cd.removed_words == 1
    assert any(t.op == "insert" and "red" in t.text for t in cd.proposed_tokens)
    assert any(t.op == "delete" and "brown" in t.text for t in cd.current_tokens)


def test_compute_diff_suppresses_near_total_rewrite():
    # statute-vs-bill with no shared lineage -> ~100% changed -> show side-by-side
    cd = compute_code_diff("alpha beta gamma delta", "one two three four five")
    assert cd is not None
    assert cd.mode == "plain"
    assert cd.changed_pct > 65.0
    assert cd.current_tokens is None and cd.proposed_tokens is None


def test_compute_diff_none_when_a_side_is_missing():
    assert compute_code_diff(None, "x") is None
    assert compute_code_diff("x", None) is None


def test_extract_subdivision_scopes_to_top_level_letter():
    text = "(a) first part here. (b) second part here. (c) third part."
    scoped = extract_subdivision(text, "(b)(1)(C)")
    assert scoped is not None
    assert scoped.startswith("(b) second part")
    assert "(c)" not in scoped
    # an unfindable marker degrades to None (caller keeps the whole section)
    assert extract_subdivision(text, "(z)") is None


async def test_build_code_context_carries_new_text_diff_and_summary(corpus):
    blocks, _meta = await build_code_context(BILL_WITH_NEW_TEXT, corpus)
    by_section = {b.bill_section_no: b for b in blocks}

    amend = by_section[1]
    assert amend.ref_state == "resolved"
    assert amend.bill_new_text and "2025" in amend.bill_new_text
    assert amend.diff is not None
    assert amend.diff["mode"] == "highlight"
    assert amend.diff["proposed_tokens"]  # something to render
    assert amend.change_summary and "amends § 1-2-113" in amend.change_summary

    repeal = by_section[2]
    assert repeal.operation == "repeal"
    assert repeal.bill_new_text is None  # repeals never carry proposed text
    assert repeal.diff is None
    assert "repeals § 1-2-113" in repeal.change_summary


async def test_build_code_context_unavailable_still_shows_proposed_text(corpus):
    bill = (
        " SECTION 1.  Arkansas Code § 9-99-999 is amended to read as follows: "
        "Some brand new proposed statutory language goes here. "
    )
    blocks, _meta = await build_code_context(bill, corpus)
    b = blocks[0]
    assert b.ref_state == "unavailable"
    assert b.current_code_text is None  # never fabricated
    assert b.bill_new_text and "proposed statutory language" in b.bill_new_text
    assert b.diff is None  # no current text -> no fake before/after
    assert "only the bill's proposed text" in b.change_summary


# An amend of a single subdivision must scope the before/after to that subdivision,
# not redline the whole section.
BILL_SUBDIV_AMEND = (
    " SECTION 1.  Arkansas Code § 26-52-302(a), concerning taxes, is amended to read as follows: "
    "(a)(1) In addition to the excise tax levied upon the gross proceeds, there is "
    "levied an excise tax of two percent (2%) upon all taxable sales. "
)


async def test_build_code_context_subdivision_anchored_diff(corpus):
    blocks, _meta = await build_code_context(BILL_SUBDIV_AMEND, corpus)
    b = blocks[0]
    assert b.ref_state == "resolved"
    assert b.subdivision == "(a)"
    assert b.diff is not None
    assert b.diff["subdivision_anchored"] is True
    assert b.diff["mode"] == "highlight"  # only "one percent (1%)" -> "two percent (2%)"
    # the (b) subdivision must NOT appear in the compared current text
    assert "one-half of one percent" not in b.diff["current_compare_text"]
