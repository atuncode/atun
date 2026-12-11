"""apply_patch (unified diff, several files/hunks, atomic) and multi_edit (several replacements in one file, atomic).

Hunks are located by content, not trusted line numbers (models miscount): exact match nearest the stated position, then
whitespace-insensitive. Nothing is written unless every hunk of every file applies."""
import json
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.tools.files import apply_write

_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")


@dataclass
class Hunk:
    start: int
    old: List[str] = field(default_factory=list)
    new: List[str] = field(default_factory=list)
    ops: List[Tuple[str, str]] = field(default_factory=list)      # (' ' | '-' | '+', text) in order


@dataclass
class FilePatch:
    path: str
    is_new: bool = False
    is_delete: bool = False
    hunks: List[Hunk] = field(default_factory=list)


def _clean(p: str) -> str:
    p = p.split("\t")[0].strip()
    return p[2:] if p[:2] in ("a/", "b/") else p


def parse(patch: str) -> List[FilePatch]:
    files: List[FilePatch] = []
    cur: Optional[FilePatch] = None
    hunk: Optional[Hunk] = None
    lines = patch.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        l = lines[i]
        if l.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            old, new = _clean(l[4:]), _clean(lines[i + 1][4:])
            cur = FilePatch(path=new if new != "/dev/null" else old, is_new=old == "/dev/null", is_delete=new == "/dev/null")
            files.append(cur)
            hunk = None
            i += 2
            continue
        m = _HUNK.match(l)
        if m and cur is not None:
            hunk = Hunk(int(m.group(1)))
            cur.hunks.append(hunk)
        elif hunk is not None:
            if l.startswith("\\"):
                pass
            elif l.startswith("+"):
                hunk.new.append(l[1:])
                hunk.ops.append(("+", l[1:]))
            elif l.startswith("-"):
                hunk.old.append(l[1:])
                hunk.ops.append(("-", l[1:]))
            elif l.startswith(" ") or l == "":
                if l == "" and i == len(lines) - 1:
                    break                                       # trailing newline of the patch itself
                hunk.old.append(l[1:])
                hunk.new.append(l[1:])
                hunk.ops.append((" ", l[1:]))
        i += 1
    return files


def _find(lines: List[str], want: List[str], near: int) -> Optional[int]:
    if not want:
        return min(max(near, 0), len(lines))
    for norm in (lambda s: s, lambda s: s.strip()):
        w = [norm(x) for x in want]
        hits = [k for k in range(len(lines) - len(w) + 1) if [norm(x) for x in lines[k:k + len(w)]] == w]
        if hits:
            return min(hits, key=lambda k: abs(k - near))
    return None


def apply_hunks(text: str, hunks: List[Hunk]) -> Tuple[Optional[str], str]:
    """(new_text, '') or (None, reason)."""
    lines = text.split("\n")
    trailing = text.endswith("\n")
    if trailing:
        lines.pop()
    shift = 0
    for n, h in enumerate(hunks, 1):
        at = _find(lines, h.old, h.start - 1 + shift)
        if at is None:
            return None, f"hunk {n} does not match the file (context or removed lines differ). Re-read the file and regenerate the patch."
        matched, rebuilt, k = lines[at:at + len(h.old)], [], 0
        for kind, txt in h.ops:
            if kind == "+":
                rebuilt.append(txt)
            else:
                if kind == " ":
                    rebuilt.append(matched[k])               # keep the FILE's own text for context (indentation may differ)
                k += 1
        lines[at:at + len(h.old)] = rebuilt
        shift += len(rebuilt) - len(h.old)
    return "\n".join(lines) + ("\n" if trailing or not text else ""), ""


def plan_patch(sess: Session, patch: str) -> Tuple[Dict[str, Tuple[Optional[str], str]], str]:
    """{path: (old_text or None, new_text)} for every file, or ({}, error). Reads only; writes nothing."""
    files = parse(patch)
    if not files:
        return {}, "error: no file sections found. Use a unified diff: '--- a/path', '+++ b/path', '@@ -l,n +l,n @@' hunks."
    out: Dict[str, Tuple[Optional[str], str]] = {}
    for fp in files:
        if fp.is_delete:
            return {}, f"error: {fp.path}: deleting files is not supported by apply_patch; use run_shell (rm) so it is approved explicitly."
        f = sess.resolve(fp.path, "write")
        if fp.is_new or not f.exists():
            if f.exists():
                return {}, f"error: {fp.path} already exists but the patch creates it."
            body = [l for h in fp.hunks for l in h.new]
            out[fp.path] = (None, "\n".join(body) + "\n")
            continue
        problem = sess.read_problem(f)
        if problem:
            return {}, problem
        old = f.read_text()
        new, why = apply_hunks(old, fp.hunks)
        if new is None:
            return {}, f"error: {fp.path}: {why}"
        out[fp.path] = (old, new)
    return out, ""


def make_patch_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def apply_patch(patch: str) -> str:
        """Apply a unified diff (one or many files and hunks; '--- /dev/null' creates a file). All-or-nothing: if any hunk fails nothing changes. Good for changes spanning several places or files; read the files first."""
        if sess.plan_only:
            return "plan mode: editing is disabled. Describe the change you would make instead."
        try:
            planned, err = plan_patch(sess, patch)
            if err:
                return err
            results = []
            for path, (old, new) in planned.items():
                results.append(apply_write(sess, path, old, new))
            return "\n".join(results)
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def multi_edit(path: str, edits: list) -> str:
        """Several exact replacements in ONE file, applied in order, all-or-nothing. edits = [{"old": "...", "new": "..."}, ...]. Each old must match exactly once (after the previous edits). Read the file first."""
        if sess.plan_only:
            return "plan mode: editing is disabled. Describe the change you would make instead."
        try:
            if isinstance(edits, str):
                edits = json.loads(edits)
            f = sess.resolve(path, "write")
            problem = sess.read_problem(f)
            if problem:
                return problem
            text = f.read_text()
            cur = text
            for n, e in enumerate(edits, 1):
                old, new = e.get("old", ""), e.get("new", "")
                c = cur.count(old) if old else 0
                if c != 1:
                    return f"error: edit {n}: `old` matches {c} places (need exactly 1). Nothing was changed."
                cur = cur.replace(old, new, 1)
            return apply_write(sess, path, text, cur, f) + f"\n({len(edits)} edits)"
        except Exception as e:
            return f"error: {e}"

    return [apply_patch, multi_edit]
