"""Code navigation tools: repo map, symbol lookup, glob, regex search. Honour `Read(...)` deny rules."""
import re
from typing import List

from langchain_core.tools import tool

from atun.code.repomap import SKIP_DIRS, find_definitions
from atun.code.repomap import repo_map as _repo_map
from atun.runtime.session import Session
from atun.security.jail import is_sensitive, real
from atun.tools.common import cut as _cut
from atun.tools.common import read_denied, read_denied_rel


def make_search_tools(sess: Session, hooked) -> list:
    _read_denied_rel = lambda rel: read_denied_rel(sess, rel)
    _read_denied = lambda f: read_denied(sess, f)

    @tool
    @hooked
    def repo_map(path: str = ".") -> str:
        """Map of the codebase: files with their classes/functions and line numbers. Use first on an unfamiliar project; pass a subfolder to zoom in."""
        try:
            sub = sess.rel(sess.resolve(path))          # asks or refuses like any other path outside the project
            return _repo_map(sess.root, 2500, sub,
                             deny=lambda rel: _read_denied_rel(rel) or is_sensitive(real(sess.root / rel)))
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def find_symbol(name: str) -> str:
        """Where a function/class/method is defined, plus the lines that reference it."""
        try:
            defs = find_definitions(sess.root, name, deny=_read_denied_rel)
            rx = re.compile(rf"\b{re.escape(name)}\b")
            refs: List[str] = []
            from atun.code.repomap import iter_files
            for f in iter_files(sess.root, deny=_read_denied_rel):
                try:
                    for n, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                        if rx.search(line):
                            refs.append(f"{sess.rel(f)}:{n}: {line.strip()[:140]}")
                except OSError:
                    continue
            return _cut("definitions:\n" + ("\n".join(defs) or "  (none found)") +
                        f"\n\nreferences ({len(refs)}):\n" + "\n".join(refs[:40]))
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def glob(pattern: str) -> str:
        """Find files by glob pattern, e.g. '**/*.py'."""
        try:
            hits = [sess.rel(p) for p in sorted(sess.root.glob(pattern))
                    if p.is_file() and not any(part in SKIP_DIRS for part in p.relative_to(sess.root).parts)
                    and not _read_denied(p) and sess.reachable(p)]
            return _cut("\n".join(hits[:200]) or "no matches")
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def search(pattern: str, path: str = ".", glob: str = "") -> str:
        """Regex search in files (like grep -rn); optional glob such as '*.py'."""
        try:
            rx = re.compile(pattern)
            base = sess.resolve(path)
            hits: List[str] = []
            files = [base] if base.is_file() else (p for p in base.rglob(glob or "*") if p.is_file())
            for f in files:
                if any(part in SKIP_DIRS for part in f.parts) or _read_denied(f) or not sess.reachable(f, also=base):
                    continue
                try:
                    for n, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                        if rx.search(line):
                            hits.append(f"{sess.rel(f)}:{n}: {line.strip()[:160]}")
                            if len(hits) >= 80:
                                return _cut("\n".join(hits) + "\n[more matches truncated]")
                except OSError:
                    continue
            return _cut("\n".join(hits) or "no matches")
        except Exception as e:
            return f"error: {e}"

    return [repo_map, find_symbol, glob, search]
