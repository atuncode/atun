"""Per-project knowledge base: a SQLite FTS5 index of files, symbols, imports and code chunks (a rebuildable cache; notes live in .atun/notes.md).

Refreshed incrementally from content hashes. Lets a small local model find code with one ranked query instead of
reading many files. Deterministic, dependency-free, no model involved."""
import hashlib
import re
import sqlite3
import time
from pathlib import Path
from typing import Callable, List, Optional

from atun.code.repomap import file_summary, iter_files, symbols_of

CHUNK_LINES, OVERLAP, MAX_FILE = 40, 6, 400_000
_IMPORT = re.compile(r"""^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+)|(?:import|export)\b[^'"\n]*\bfrom\s+['"]([^'"]+)['"]|"""
                     r"""(?:const|let|var)\s+\w+\s*=\s*require\(['"]([^'"]+)['"]\)|#\s*include\s*[<"]([^>"]+)[>"]|use\s+([\w:]+);)""")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,}")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|_")
SCHEMA = """
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, sha TEXT, size INTEGER, summary TEXT);
CREATE TABLE IF NOT EXISTS symbols(path TEXT, kind TEXT, name TEXT, line INTEGER);
CREATE INDEX IF NOT EXISTS sym_name ON symbols(name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS imports(path TEXT, module TEXT);
CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, text TEXT, created REAL);      -- legacy: read once by Session.notes, then ignored
CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(path UNINDEXED, start UNINDEXED, stop UNINDEXED, body, terms, tokenize='porter unicode61');
"""


def split_identifiers(text: str) -> str:
    """'parseHttpHeader' / 'parse_http_header' -> 'parse http header', so natural-language queries match code names."""
    out = set()
    for w in _WORD.findall(text):
        parts = [p.lower() for p in _CAMEL.split(w) if p]
        if len(parts) > 1:
            out.update(parts)
    return " ".join(sorted(out))


def fts_query(q: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z0-9_]+", q.lower()) if len(w) > 1]
    toks: List[str] = []
    for w in words:
        toks.extend(p for p in w.split("_") if len(p) > 1)
        if "_" not in w:
            toks.append(w)
    return " OR ".join(f'"{t}"' for t in dict.fromkeys(toks))


class KnowledgeBase:
    def __init__(self, root: Path, db: Path):
        self.root = Path(root)
        db.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(db), check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.last_refresh = 0.0

    # ---------------------------------------------------------------- indexing
    def refresh(self, deny: Optional[Callable[[str], bool]] = None, limit: int = 3000) -> dict:
        known = {p: s for p, s in self.db.execute("SELECT path, sha FROM files")}
        seen, added, changed = set(), 0, 0
        for f in iter_files(self.root, limit=limit, deny=deny):
            rel = str(f.relative_to(self.root)).replace("\\", "/")
            seen.add(rel)
            try:
                if f.stat().st_size > MAX_FILE:
                    continue
                data = f.read_bytes()
            except OSError:
                continue
            sha = hashlib.sha1(data).hexdigest()
            if known.get(rel) == sha:
                continue
            if rel in known:
                changed += 1
                self._drop(rel)
            else:
                added += 1
            self._index(rel, f, data.decode("utf-8", "replace"), sha)
        gone = [p for p in known if p not in seen]
        for p in gone:
            self._drop(p)
        self.db.commit()
        self.last_refresh = time.time()
        return {"added": added, "changed": changed, "removed": len(gone), "files": len(seen)}

    def _drop(self, rel: str) -> None:
        for t in ("files", "symbols", "imports", "chunks"):
            self.db.execute(f"DELETE FROM {t} WHERE path=?", (rel,))

    def _index(self, rel: str, f: Path, text: str, sha: str) -> None:
        self.db.execute("INSERT INTO files VALUES(?,?,?,?)", (rel, sha, len(text), file_summary(f, text[:6000])))
        for kind, name, line in symbols_of(f):
            self.db.execute("INSERT INTO symbols VALUES(?,?,?,?)", (rel, kind, name, line))
        mods = {next(g for g in m.groups() if g) for m in map(_IMPORT.match, text.splitlines()[:400]) if m}
        self.db.executemany("INSERT INTO imports VALUES(?,?)", [(rel, m) for m in sorted(mods)])
        lines = text.splitlines()
        step = CHUNK_LINES - OVERLAP
        for i in range(0, max(len(lines), 1), step):
            body = "\n".join(lines[i:i + CHUNK_LINES])
            if body.strip():
                self.db.execute("INSERT INTO chunks VALUES(?,?,?,?,?)",
                                (rel, i + 1, min(i + CHUNK_LINES, len(lines)), body, split_identifiers(body) + " " + split_identifiers(rel)))
            if i + CHUNK_LINES >= len(lines):
                break

    # ---------------------------------------------------------------- queries
    def search(self, query: str, limit: int = 8) -> List[dict]:
        """Ranked hits: symbol-name matches first, then best chunks (at most 2 per file), each with file:line."""
        hits: List[dict] = []
        q = query.strip()
        for w in dict.fromkeys(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", q)):
            for path, kind, name, line in self.db.execute(
                    "SELECT path, kind, name, line FROM symbols WHERE name = ? COLLATE NOCASE LIMIT 5", (w,)):
                hits.append({"path": path, "line": line, "kind": "symbol", "text": f"{kind} {name}"})
        match = fts_query(q)
        if match:
            per_file: dict = {}
            for path, start, stop, body in self.db.execute(
                    "SELECT path, start, stop, body FROM chunks WHERE chunks MATCH ? ORDER BY bm25(chunks, 0, 0, 0, 1.0, 0.5) LIMIT ?",
                    (match, limit * 4)):
                if per_file.get(path, 0) >= 2:
                    continue
                per_file[path] = per_file.get(path, 0) + 1
                hits.append({"path": path, "line": start, "end": stop, "kind": "chunk", "text": _best_lines(body, q, start)})
        seen, out = set(), []
        for h in hits:
            k = (h["path"], h["line"])
            if k not in seen:
                seen.add(k)
                out.append(h)
        return out[:limit]

    def summary(self, path: str) -> str:
        r = self.db.execute("SELECT summary FROM files WHERE path=?", (path,)).fetchone()
        return r[0] if r else ""

    def importers(self, module: str) -> List[str]:
        return [p for (p,) in self.db.execute("SELECT path FROM imports WHERE module = ? OR module LIKE ? ORDER BY path LIMIT 30",
                                              (module, f"%{module}"))]

    def stats(self) -> dict:
        n = lambda t: self.db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]  # noqa: E731
        return {"files": n("files"), "symbols": n("symbols"), "chunks": n("chunks")}

    def close(self) -> None:
        self.db.close()


def _best_lines(body: str, query: str, start: int, width: int = 6) -> str:
    """The few lines of a chunk that mention the query terms (or its head), numbered."""
    terms = {w.lower() for w in re.findall(r"[A-Za-z0-9_]{2,}", query)}
    lines = body.splitlines()
    idx = next((i for i, l in enumerate(lines) if any(t in l.lower() for t in terms)), 0)
    lo = max(0, min(idx - 1, len(lines) - width))
    return "\n".join(f"{start + i}\t{l[:160]}" for i, l in enumerate(lines[lo:lo + width], lo))
