"""atun.tools.claims: flagging hedged/unverified-sounding language in review-style documents, and its hook into
write_file/edit_file. Regression context: CODE_REVIEW.md stated three things as fact ("langgraph may be
vestigial", "no LICENSE file", "the marker should be a UUID, not a constant") that were all actually wrong -
each one started as hedged language in the body that hardened into a stated fact in the summary."""
from atun.runtime.session import Session
from atun.tools.claims import find_unverified_claims, looks_like_review
from atun.tools.registry import make_tools


def T(s):
    return {t.name: t for t in make_tools(s)}


def test_looks_like_review_is_narrow():
    assert looks_like_review("CODE_REVIEW", "# Notes") is True
    assert looks_like_review("security_audit", "# Notes") is True
    assert looks_like_review("notes", "# Findings from the audit") is True
    assert looks_like_review("README", "normal docs, nothing special") is False
    assert looks_like_review("plan", "we might ship this Friday") is False          # not a review doc at all


def test_hedges_and_negative_claims_are_flagged():
    text = (
        "## LangGraph\n"
        "The dependency may be vestigial; check whether it is imported anywhere else.\n"
        "## Packaging\n"
        "No LICENSE file is visible in the overview.\n"
        "## Fine\n"
        "This part was read directly and confirmed against the source.\n"
    )
    flagged = find_unverified_claims(text)
    assert any("may be vestigial" in f for f in flagged)
    assert any("No LICENSE file" in f for f in flagged)
    assert not any("confirmed against the source" in f for f in flagged)


def test_suggestion_lines_are_not_flagged():
    """Advice is SUPPOSED to be hedged ('consider', 'might help') - only descriptive claims about the
    current state of the project are worth re-checking."""
    text = "**Suggestion:** it might help to split this into two modules.\n"
    assert find_unverified_claims(text) == []


def test_front_matter_rules_and_tables_are_not_scanned_but_headings_are():
    """The real CODE_REVIEW.md put its false claims straight in section headings (e.g. "### 7.3 No LICENSE file
    visible"), so headings must be scanned; only pure structural lines (--- rules, table rows) are skipped."""
    text = "### 7.3 No LICENSE file visible\n---\n| no | missing |\n"
    flagged = find_unverified_claims(text)
    assert len(flagged) == 1 and "No LICENSE file visible" in flagged[0]


def test_results_are_deduplicated_and_capped():
    text = "\n".join(f"X may be unused in file {i}." for i in range(20))
    flagged = find_unverified_claims(text, max_items=3)
    assert len(flagged) == 3


def test_write_file_flags_a_review_doc_but_not_an_ordinary_one(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    t = T(s)
    out = t["write_file"].invoke({"path": "CODE_REVIEW.md", "content": "The dependency may be vestigial.\nNo LICENSE file.\n"})
    assert "Before trusting this review, re-check" in out and "may be vestigial" in out

    out2 = t["write_file"].invoke({"path": "NOTES.md", "content": "The dependency may be vestigial.\nNo LICENSE file.\n"})
    assert "Before trusting this review" not in out2         # same hedged text, but not a review-named document
