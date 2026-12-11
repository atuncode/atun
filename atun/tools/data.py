"""sql (read-only queries on SQLite files and CSV/TSV files) and deps (outdated / vulnerable dependencies per ecosystem)."""
import csv
import re
import sqlite3
from pathlib import Path
from typing import List, Optional

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.tools.common import cut as _cut
from atun.tools.shell import gated_run

READ_ONLY = re.compile(r"^\s*(select|with|explain|pragma\s+(table_info|table_list|index_list|foreign_key_list|database_list)|values)\b", re.I)


def render(cols: List[str], rows: List[tuple], limit: int) -> str:
    shown = rows[:limit]
    cells = [[("NULL" if v is None else str(v))[:60] for v in r] for r in shown]
    widths = [max([len(c)] + [len(r[i]) for r in cells]) for i, c in enumerate(cols)]
    line = lambda vals: " | ".join(v.ljust(w) for v, w in zip(vals, widths, strict=True))  # noqa: E731
    out = [line(cols), "-+-".join("-" * w for w in widths)] + [line(r) for r in cells]
    if len(rows) > limit:
        out.append(f"... {len(rows) - limit} more rows (raise limit or add LIMIT/WHERE)")
    return "\n".join(out)


def _typed(v: str):
    """CSV cells are text; numbers must compare as numbers (so `pop > 100` works)."""
    v = v.strip()
    for conv in (int, float):
        try:
            return conv(v)
        except ValueError:
            continue
    return v


def load_csv(con: sqlite3.Connection, f: Path) -> str:
    with open(f, newline="", errors="replace") as fh:
        sample = fh.read(4096)
        fh.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        rows = list(csv.reader(fh, dialect))
    if not rows:
        raise ValueError("empty file")
    cols = [re.sub(r"\W+", "_", c.strip()) or f"c{i}" for i, c in enumerate(rows[0])]
    con.execute("CREATE TABLE t(" + ",".join(f'"{c}"' for c in cols) + ")")
    con.executemany(f"INSERT INTO t VALUES({','.join('?' * len(cols))})", [[_typed(c) for c in r + [""] * (len(cols) - len(r))] for r in rows[1:]])
    return f"table t({', '.join(cols)}), {len(rows) - 1} rows"


def run_query(f: Path, query: str, limit: int = 50) -> str:
    if not READ_ONLY.match(query):
        raise ValueError("only read-only queries are allowed (SELECT / WITH / EXPLAIN / PRAGMA table_info)")
    if ";" in query.strip().rstrip(";"):
        raise ValueError("one statement at a time")
    note = ""
    if f.suffix.lower() in (".csv", ".tsv", ".txt"):
        con = sqlite3.connect(":memory:")
        note = load_csv(con, f) + "\n"
    else:
        con = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
    try:
        cur = con.execute(query)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(10_000)
        return note + (render(cols, rows, limit) if cols else "(no result)")
    finally:
        con.close()


def detect(root: Path) -> List[str]:
    found = []
    if any((root / n).exists() for n in ("pyproject.toml", "requirements.txt", "setup.py", "Pipfile")):
        found.append("python")
    if (root / "package.json").exists():
        found.append("node")
    if (root / "Cargo.toml").exists():
        found.append("rust")
    if (root / "go.mod").exists():
        found.append("go")
    return found


COMMANDS = {
    ("python", "outdated"): "python3 -m pip list --outdated --format=columns",
    ("python", "audit"): "pip-audit",
    ("python", "list"): "python3 -m pip list --format=columns",
    ("node", "outdated"): "npm outdated",
    ("node", "audit"): "npm audit --omit=dev",
    ("node", "list"): "npm ls --depth=0",
    ("rust", "outdated"): "cargo outdated --root-deps-only",
    ("rust", "audit"): "cargo audit",
    ("rust", "list"): "cargo tree --depth 1",
    ("go", "outdated"): "go list -u -m all",
    ("go", "audit"): "govulncheck ./...",
    ("go", "list"): "go list -m all",
}


def make_data_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def sql(database: str, query: str, limit: int = 50) -> str:
        """Run a READ-ONLY SQL query on a SQLite file (.db/.sqlite) or on a CSV/TSV file (loaded as table `t`). Start with `SELECT name FROM sqlite_master` or `PRAGMA table_info(t)` to see the schema."""
        try:
            f = sess.resolve(database)
            if sess.policy.decide("Read", sess.rel(f), str(f)) == "deny":
                return f"DENIED by a permission rule: reading {sess.rel(f)} is not allowed."
            if not f.is_file():
                return f"error: {database} is not a file"
            return _cut(run_query(f, query, max(1, min(limit, 500))))
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:300]}"

    @tool
    @hooked
    def deps(action: str = "outdated", ecosystem: str = "") -> str:
        """Dependencies of this project: action = outdated | audit (known vulnerabilities) | list. ecosystem is auto-detected (python, node, rust, go). Runs the ecosystem's own tool through the command gate."""
        if action not in ("outdated", "audit", "list"):
            return "error: action must be outdated, audit or list"
        kinds = [ecosystem] if ecosystem else detect(sess.root)
        if not kinds:
            return "no dependency manifest found (pyproject.toml, requirements.txt, package.json, Cargo.toml, go.mod)"
        out: List[str] = []
        for k in kinds:
            cmd: Optional[str] = COMMANDS.get((k, action))
            if not cmd:
                out.append(f"[{k}] unsupported")
                continue
            res = gated_run(sess, cmd)
            if "not found" in res or "[exit 127]" in res:
                res += f"\n(install the tool for {k} {action}: {cmd.split()[0]})"
            out.append(f"[{k}] {cmd}\n{res}")
        return _cut("\n\n".join(out))

    return [sql, deps]
