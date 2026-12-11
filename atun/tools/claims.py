"""Flags language in a written document that reads as an unverified guess rather than a checked fact.

Why: a code review the model wrote (CODE_REVIEW.md) stated three things that were simply wrong -
"LangGraph may be vestigial" (it is actively used), "the shell marker should be a random UUID, not a
constant" (it already is), "no LICENSE file" (one exists). In each case the model's own body text used
hedged or deferred language ("may be", "check whether") and that hedge silently hardened into a stated
fact by the time it reached a prioritised summary - with nothing in the pipeline ever forcing the claim
to be checked against the project.

This module is NOT a fact-checker: telling a confirmed claim from a lucky guess would mean re-deriving
the model's whole research process, which is not reliable to automate generically. What IS reliable is
noticing the LANGUAGE pattern - a hedge, a "someone should verify this", or a flat claim that something
is missing/unused - and asking the writer to re-confirm or soften it before the document is trusted, the
same way a syntax check asks for a fix before the model moves on. Advisory only; it never blocks a write.
"""
import re
from typing import List

REVIEW_NAME = re.compile(r"(?i)\b(review|audit|findings)\b")

_HEDGE = re.compile(r"(?i)\b(may be|might be|possibly|probably|likely|perhaps|i think|it seems|seems to|appears to|could be)\b")
_DEFERRED = re.compile(r"(?i)\b(check whether|verify (?:that|whether)|should (?:check|verify)|worth (?:checking|verifying)|consider checking)\b")
_NEGATIVE = re.compile(r"(?i)\bno\s+[`*]*[A-Z][\w.]*(?:\.\w+)?[`*]*\s+file\b|\b(?:not|never)\s+(?:used|imported|called|referenced|present)\b"
                       r"|\bvestigial\b|\bdead\s+(?:code|weight)\b|\bunused\b|\bmissing\b")
_REASONS = ((_HEDGE, "hedge"), (_DEFERRED, "says to verify but does not show it was verified"), (_NEGATIVE, "flat claim something is missing/unused"))

_SKIP = re.compile(r"^\s*(?:-{3,}\s*$|\|)")                          # front-matter rules, table rows (headings ARE scanned:
                                                                      # this project's own review put claims straight in them, e.g. "### No LICENSE file")
_SUGGESTION = re.compile(r"(?i)^\s*(?:[-*]\s*)?\*\*suggestion")      # advice is meant to be hedged; only flag descriptive claims


def looks_like_review(path_stem: str, markup: str) -> bool:
    """Worth scanning: the file's own name says review/audit/findings, or its front matter / opening text does.
    Deliberately narrow - this must not fire on ordinary prose that happens to say "might" in passing."""
    normalized = re.sub(r"[_-]", " ", path_stem)      # CODE_REVIEW / security-audit: \b alone misses it (_/- are word chars)
    return bool(REVIEW_NAME.search(normalized) or REVIEW_NAME.search(markup[:800]))


def find_unverified_claims(markup: str, max_items: int = 8) -> List[str]:
    """Lines that read as a guess or an unconfirmed negative claim. Advisory: flags the LANGUAGE, not the
    truth of the claim - the writer (or a human) still has to look. Short, de-duplicated warning strings."""
    out: List[str] = []
    seen = set()
    for line in markup.splitlines():
        if not line.strip() or _SKIP.match(line) or _SUGGESTION.match(line):
            continue
        why = next((label for pat, label in _REASONS if pat.search(line)), None)
        if why is None:
            continue
        snippet = line.strip().lstrip("-*").strip()[:140]
        key = snippet[:60]
        if key in seen:
            continue
        seen.add(key)
        out.append(f'unverified ({why}): "{snippet}" — confirm with a tool call (grep/read) before trusting this, or soften it')
        if len(out) >= max_items:
            break
    return out
