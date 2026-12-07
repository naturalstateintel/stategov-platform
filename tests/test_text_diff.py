"""Unit tests for the bill-version redline diff engine. Pure — no DB, no net."""

from __future__ import annotations

from legtrack_platform.workers.text_diff import (
    diff_texts,
    inline_diff,
    normalize_lines,
)


def test_normalize_collapses_whitespace_and_drops_blanks() -> None:
    raw = "  SECTION 1.   The   agency\n\n\n  shall act.  \n"
    assert normalize_lines(raw) == ["SECTION 1. The agency", "shall act."]


def test_normalize_empty() -> None:
    assert normalize_lines("") == []
    assert normalize_lines("   \n\n  ") == []


def test_identical_texts_have_no_changes() -> None:
    text = "SECTION 1.\nThe agency shall act.\nSECTION 2."
    result = diff_texts(text, text)
    assert result["summary"]["added"] == 0
    assert result["summary"]["removed"] == 0
    assert result["summary"]["changed"] == 0
    assert result["summary"]["unchanged"] == 3
    assert result["summary"]["changed_pct"] == 0.0
    assert all(seg["op"] == "equal" for seg in result["segments"])


def test_pure_insertion() -> None:
    old = "line one\nline three"
    new = "line one\nline two\nline three"
    result = diff_texts(old, new)
    assert result["summary"]["added"] == 1
    assert result["summary"]["removed"] == 0
    ops = [s["op"] for s in result["segments"]]
    assert "insert" in ops
    insert_seg = next(s for s in result["segments"] if s["op"] == "insert")
    assert insert_seg["new_lines"] == ["line two"]


def test_pure_deletion() -> None:
    old = "keep\nremove me\nkeep too"
    new = "keep\nkeep too"
    result = diff_texts(old, new)
    assert result["summary"]["removed"] == 1
    assert result["summary"]["added"] == 0
    delete_seg = next(s for s in result["segments"] if s["op"] == "delete")
    assert delete_seg["old_lines"] == ["remove me"]


def test_word_level_change_marks_only_the_changed_word() -> None:
    old = "The agency may adopt rules."
    new = "The agency shall adopt rules."
    result = diff_texts(old, new)
    assert result["summary"]["changed"] == 1
    replace_seg = next(s for s in result["segments"] if s["op"] == "replace")
    # 1:1 line replace → inline word diff present.
    assert "inline" in replace_seg
    tokens = replace_seg["inline"][0]
    ops = [(t["op"], t["text"]) for t in tokens]
    assert ("delete", "may") in ops
    assert ("insert", "shall") in ops
    assert ("equal", "The agency") in ops


def test_inline_diff_directly() -> None:
    tokens = inline_diff("a b c d", "a x c d")
    assert tokens == [
        {"op": "equal", "text": "a"},
        {"op": "delete", "text": "b"},
        {"op": "insert", "text": "x"},
        {"op": "equal", "text": "c d"},
    ]


def test_changed_pct_is_proportional() -> None:
    # 1 changed line out of 3 total comparable lines → 33.3%.
    old = "A\nThe agency may act.\nC"
    new = "A\nThe agency shall act.\nC"
    result = diff_texts(old, new)
    assert result["summary"]["unchanged"] == 2
    assert result["summary"]["changed"] == 1
    assert result["summary"]["changed_pct"] == 33.3


def test_block_replace_without_inline_when_line_counts_differ() -> None:
    old = "one\ntwo"
    new = "alpha\nbeta\ngamma"
    result = diff_texts(old, new)
    replace_seg = next(s for s in result["segments"] if s["op"] == "replace")
    # 2 → 3 lines: not a clean 1:1, so no inline pairing.
    assert "inline" not in replace_seg
    assert replace_seg["old_lines"] == ["one", "two"]
    assert replace_seg["new_lines"] == ["alpha", "beta", "gamma"]
