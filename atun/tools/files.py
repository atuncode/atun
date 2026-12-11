"""File tools: read, edit (exact / whitespace-tolerant / by line), write, undo; syntax check after every edit."""
import difflib
import os
from pathlib import Path
from typing import Optional, Tuple

from langchain_core.tools import tool

from atun.code.instructions import nested_instructions
from atun.code.languages import by_extension, expand
from atun.code.repomap import SKIP_DIRS
from atun.runtime.session import Session
from atun.security.redact import is_secret_file, redact
from atun.security.sandbox import execute
from atun.tools.claims import find_unverified_claims, looks_like_review
from atun.tools.common import LINENO_PREFIX as _LINENO_PREFIX
from atun.tools.common import cut as _cut


def _diff(path: str, old: str, new: str) -> str:
    d = list(difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", lineterm="", n=2))
    return "\n".join(d[:60]) + ("\n..." if len(d) > 60 else "") if d else f"(no change) {path}"


def syntax_check(sess: Session, f: Path) -> str:
    """Fast syntax check after an edit. '' when not applicable."""
    if f.suffix == ".py":
        try:
            compile(f.read_text(), str(f), "exec")
            return "syntax OK"
        except SyntaxError as e:
            return f"SYNTAX ERROR line {e.lineno}: {e.msg}\n  {(e.text or '').strip()}"
    lang = by_extension(f.name)
    if not lang or not lang.check or not lang.available:
        return ""
    r = execute(expand(lang.check, str(f), ""), f.parent, phase="syntax", timeout=20, mem_limit=lang.mem_limit)
    return "syntax OK" if r.ok else "SYNTAX ERROR:\n" + _cut((r.stderr or r.stdout).strip(), 800)


def _fuzzy_find(text: str, old: str) -> Optional[Tuple[int, int]]:
    """Find `old` in `text` ignoring leading/trailing whitespace per line. Returns (start_line, end_line) 0-based
    half-open, only if the match is unique."""
    want = [l.strip() for l in old.strip("\n").splitlines()]
    if not want or not any(want):
        return None
    have = [l.strip() for l in text.splitlines()]
    hits = [i for i in range(len(have) - len(want) + 1) if have[i:i + len(want)] == want]
    return (hits[0], hits[0] + len(want)) if len(hits) == 1 else None


def _reindent(new: str, orig_first_line: str, new_first_line: str) -> str:
    """Shift `new` so its first line has the same indentation as the file's original first line."""
    ind_o = len(orig_first_line) - len(orig_first_line.lstrip())
    ind_n = len(new_first_line) - len(new_first_line.lstrip())
    if ind_o == ind_n:
        return new
    out = []
    for l in new.splitlines():
        if not l.strip():
            out.append(l)
        elif ind_o > ind_n:
            out.append(" " * (ind_o - ind_n) + l)
        else:
            cut = min(ind_n - ind_o, len(l) - len(l.lstrip()))
            out.append(l[cut:])
    return "\n".join(out)


def apply_write(sess: Session, path: str, old: Optional[str], new: str, f: Optional[Path] = None) -> str:
    """Approve (per mode), write, record for undo, syntax-check. Returns a status string for the model."""
    f = f or sess.resolve(path, "write")          # callers pass the path they already resolved: ask only once
    problem = sess.read_problem(f)
    if problem:
        sess.log("edit.refused", path=path, reason="read-before-edit")
        return problem
    if ".git" in f.parts:
        return "DENIED: files inside .git/ are protected."
    if "[REDACTED" in new and "[REDACTED" not in (old or ""):
        return ("DENIED: the new content contains a [REDACTED] placeholder (secrets are hidden from you). "
                "Do not write redacted values back; edit only the lines you need with replace_lines.")
    rule = sess.policy.decide("Edit", sess.rel(f), str(f))
    if rule == "deny":
        sess.log("edit.denied", path=path, reason="permission rule")
        return f"DENIED by a permission rule: editing {sess.rel(f)} is not allowed."
    diff = _diff(path, old or "", new)
    force_ask = rule == "ask" or bool(sess._hook_ask)
    mode = "manual" if sess.policy.locked else sess.mode
    if force_ask or (mode == "manual" and rule != "allow"):
        if sess.confirm_edit:
            ok = sess.confirm_edit(path, diff)
        else:
            ok = sess.allow_mutating and not force_ask
        if not ok:
            sess.log("edit.declined", path=path)
            return "USER DECLINED this edit. Do not retry it; ask what they want instead."
    else:
        sess.on_event(diff)
    sess.before_mutation()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(new)
    sess.mark_read(f)                              # the model knows what it just wrote
    sess.edits.append((sess.rel(f), old))
    sess.log("edit", path=path, new_file=old is None, bytes=len(new))
    chk = syntax_check(sess, f)
    claims = ""
    if f.suffix.lower() in (".md", ".markdown") and looks_like_review(f.stem, new):
        flagged = find_unverified_claims(new)
        if flagged:
            claims = ("\n[Before trusting this review, re-check these - a hedge or a 'missing/unused' claim earlier in "
                       "this project was stated as fact without actually being verified:]\n" + "\n".join(f"- {w}" for w in flagged))
    where = sess.rel(f)
    note = ""
    if not os.path.isabs(path) and Path(where) != Path(os.path.normpath(path)):        # say where it REALLY went: it differs when the shell is in a sub-folder
        note = f" (written to {where}: relative paths start at the shell's folder, not the project root)"
    return f"edited {path}{note}" + (f"\n{chk}" if chk else "") + claims


def make_file_tools(sess: Session, hooked) -> list:
    def _apply(path: str, old: Optional[str], new: str, f: Optional[Path] = None) -> str:
        return apply_write(sess, path, old, new, f)

    @tool
    @hooked
    def list_dir(path: str = ".", depth: int = 1) -> str:
        """List a directory; depth=2 or 3 shows a tree. Hidden and build directories are skipped."""
        try:
            d = sess.resolve(path)
            rows: list = []

            def walk(directory, level):
                for e in sorted(directory.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                    if e.name in SKIP_DIRS or len(rows) >= 150:
                        continue
                    rows.append("  " * level + e.name + ("/" if e.is_dir() else f"  ({e.stat().st_size}b)"))
                    if e.is_dir() and level + 1 < max(1, min(depth, 3)) and not e.name.startswith("."):
                        walk(e, level + 1)
            walk(d, 0)
            return _cut("\n".join(rows) + ("\n[list truncated at 150 entries]" if len(rows) >= 150 else "") or "(empty)")
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def read_file(path: str, start_line: int = 1, max_lines: int = 300) -> str:
        """Read a file with line numbers. Use start_line/max_lines to page through big files."""
        try:
            f = sess.resolve(path)
            if sess.policy.decide("Read", sess.rel(f), str(f)) == "deny":
                return f"DENIED by a permission rule: reading {sess.rel(f)} is not allowed."
            if f.stat().st_size > 5_000_000:
                return "error: file larger than 5 MB; use search or read a different file"
            raw = f.read_text(errors="replace")
            sess.mark_read(f)
            secret = is_secret_file(sess.rel(f))
            lines = (redact(raw) if secret else raw).splitlines()
            s0 = max(start_line - 1, 0)
            chunk = lines[s0: s0 + max_lines]
            body = "\n".join(f"{i}\t{l}" for i, l in enumerate(chunk, s0 + 1))
            more = f"\n[{len(lines)} lines total]" if len(lines) > s0 + max_lines else ""
            note = "[secrets in this file are redacted; never write [REDACTED] values back]\n" if secret else ""
            nested = nested_instructions(sess, f)
            return _cut(note + body + more) + (f"\n\n{nested}" if nested else "")
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def write_file(path: str, content: str, append: bool = False) -> str:
        """Create a new file, or overwrite one completely. append=true adds `content` to the end of an existing file (for long files, in parts)."""
        if sess.plan_only:
            return "plan mode: writing is disabled. Describe the change you would make instead."
        try:
            f = sess.resolve(path, "write")
            old = f.read_text(errors="replace") if f.exists() else None
            if append and old is not None:
                content = old + ("" if not old or old.endswith("\n") else "\n") + content
            return _apply(path, old, content, f)
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def edit_file(path: str, old: str, new: str, replace_all: bool = False) -> str:
        """Replace `old` with `new` in a file. Copy `old` exactly from read_file, without the line numbers. replace_all=true for several matches."""
        if sess.plan_only:
            return "plan mode: editing is disabled. Describe the change you would make instead."
        try:
            f = sess.resolve(path, "write")
            text = f.read_text()
            old = _LINENO_PREFIX.sub("", old)           # model copied the `N<TAB>` prefix from read_file
            n = text.count(old) if old else 0
            if n == 1 or (n > 1 and replace_all):
                return _apply(path, text, text.replace(old, new) if replace_all else text.replace(old, new, 1), f)
            if n > 1:
                return f"error: `old` matches {n} places. Add surrounding lines to make it unique, or set replace_all=true."
            span = _fuzzy_find(text, old)                # tolerant: whitespace-insensitive, must be unique
            if span:
                lines = text.splitlines()
                first_old = lines[span[0]]
                repl = _reindent(new.strip("\n"), first_old, old.strip("\n").splitlines()[0])
                new_text = "\n".join(lines[:span[0]] + repl.splitlines() + lines[span[1]:]) + ("\n" if text.endswith("\n") else "")
                return _apply(path, text, new_text, f) + "\n(matched ignoring whitespace differences)"
            return ("error: `old` not found. Use read_file to copy the exact current text, or use replace_lines with "
                    "line numbers.")
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def replace_lines(path: str, start_line: int, end_line: int, new: str) -> str:
        """Replace lines start_line..end_line (inclusive, as shown by read_file) with `new`. end_line = start_line - 1 inserts. The most reliable edit."""
        if sess.plan_only:
            return "plan mode: editing is disabled. Describe the change you would make instead."
        try:
            f = sess.resolve(path, "write")
            text = f.read_text()
            lines = text.splitlines()
            if not (1 <= start_line <= len(lines) + 1) or end_line < start_line - 1 or end_line > len(lines):
                return f"error: invalid range {start_line}-{end_line}; file has {len(lines)} lines"
            repl = _LINENO_PREFIX.sub("", new).splitlines()
            new_text = "\n".join(lines[:start_line - 1] + repl + lines[end_line:]) + ("\n" if text.endswith("\n") else "")
            return _apply(path, text, new_text, f)
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def undo_last_edit() -> str:
        """Undo the last edit or file creation of this session."""
        if sess.plan_only:
            return "plan mode: nothing to undo"
        return sess.undo()

    return [list_dir, read_file, write_file, edit_file, replace_lines, undo_last_edit]
