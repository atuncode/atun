"""Cheap, dependency-free codebase map: files + top-level symbols. Gives a small local model the lay of the land."""
import ast
import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build", ".terraform", ".idea",
             ".pytest_cache", ".mypy_cache", "workspace", ".atun", "vendor", ".next", "egg-info"}
CODE_EXT = {".py", ".pl", ".pm", ".sh", ".c", ".h", ".cpp", ".hpp", ".cc", ".go", ".rs", ".java", ".js", ".ts", ".tsx",
            ".jsx", ".rb", ".php", ".tf", ".sql", ".yml", ".yaml", ".toml", ".json", ".md"}
SYMBOL_EXT = CODE_EXT - {".json", ".md", ".yml", ".yaml", ".toml", ".sql"}

_RX = {
    ".pl": r"^\s*(sub|package)\s+([\w:]+)", ".pm": r"^\s*(sub|package)\s+([\w:]+)",
    ".sh": r"^\s*(function\s+)?(\w+)\s*\(\)\s*\{?|^\s*(function)\s+(\w+)",
    ".c": r"^[A-Za-z_][\w\s\*]*?\b(\w+)\s*\([^;]*$", ".h": r"^[A-Za-z_][\w\s\*]*?\b(\w+)\s*\([^;]*;?$",
    ".cpp": r"^[A-Za-z_][\w\s\*:&<>]*?\b(\w+)\s*\([^;]*$", ".hpp": r"^(class|struct)\s+(\w+)", ".cc": r"^[A-Za-z_][\w\s\*:&<>]*?\b(\w+)\s*\([^;]*$",
    ".go": r"^(func\s+(?:\([^)]*\)\s*)?(\w+)|type\s+(\w+))",
    ".rs": r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(fn|struct|enum|trait|impl|mod)\s+(\w+)",
    ".java": r"^\s*(?:public|private|protected|static|final|abstract|\s)*\s*(class|interface|enum|record)\s+(\w+)|^\s*(?:public|private|protected)[\w<>\[\], ]*\s+(\w+)\s*\(",
    ".js": r"^\s*(?:export\s+)?(?:async\s+)?(function|class)\s+(\w+)|^\s*(?:export\s+)?const\s+(\w+)\s*=\s*(?:async\s*)?\(",
    ".rb": r"^\s*(def|class|module)\s+([\w.:]+)", ".php": r"^\s*(?:public|private|protected|static|\s)*(function|class|interface|trait)\s+(\w+)",
    ".tf": r'^(resource|module|variable|output|data)\s+"([^"]+)"(?:\s+"([^"]+)")?',
}
_RX[".ts"] = _RX[".tsx"] = _RX[".jsx"] = _RX[".js"]
_C_KEYWORDS = {"if", "for", "while", "switch", "return", "else", "sizeof", "do"}


def _rel(p: Path, base: Path) -> str:
    """Path as the deny callback sees it: relative to the project, or absolute for files outside it."""
    try:
        return str(p.relative_to(base)).replace(os.sep, "/")
    except ValueError:
        return str(p).replace(os.sep, "/")


def iter_files(root: Path, limit: int = 2000, deny=None, rel_to: Optional[Path] = None):
    """Source files under `root`. `deny` is called with each file's path relative to `rel_to` (the PROJECT root, default
    `root`): a deny rule must see the same path no matter which subdirectory is being listed."""
    n = 0
    for p in sorted(root.rglob("*")):
        parts = p.relative_to(root).parts
        if any(part in SKIP_DIRS or part.endswith(".egg-info") or part.startswith(".") for part in parts):
            continue
        if p.is_file() and p.suffix.lower() in CODE_EXT:
            if deny and deny(_rel(p, rel_to or root)):
                continue
            yield p
            n += 1
            if n >= limit:
                return


def symbols_of(path: Path) -> List[Tuple[str, str, int]]:
    """[(kind, name, line)] for a source file."""
    ext = path.suffix.lower()
    if ext not in SYMBOL_EXT:
        return []
    try:
        text = path.read_text(errors="ignore")
    except OSError:
        return []
    out: List[Tuple[str, str, int]] = []
    if ext == ".py":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return [("!", "SYNTAX ERROR", 1)]
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append(("def", node.name, node.lineno))
            elif isinstance(node, ast.ClassDef):
                out.append(("class", node.name, node.lineno))
                out += [("  def", f"{node.name}.{m.name}", m.lineno) for m in node.body
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
        return out
    rx = re.compile(_RX.get(ext, r"$^"))
    for i, line in enumerate(text.splitlines(), 1):
        m = rx.match(line)
        if m:
            groups = [g for g in m.groups() if g]
            name = groups[-1] if groups else "?"
            if name in _C_KEYWORDS or len(name) < 2:
                continue
            kind = groups[0] if len(groups) > 1 and groups[0].isalpha() and groups[0] != name else "sym"
            out.append((kind.strip(), name, i))
    return out


ENTRY_POINTS = {"main.py", "__main__.py", "cli.py", "app.py", "server.py", "manage.py", "index.js", "main.js", "main.go",
                "main.rs", "Main.java", "main.c", "main.cpp", "index.ts"}
SMALL_PROJECT = 15            # at most this many files: describe every one, with symbols
MAX_SYMBOLS = 8
_COMMENT = re.compile(r"^\s*(?:/\*+|\*+|//+|#+|--|;+)\s?(.*?)\s*(?:\*/)?\s*$")
_BORING = re.compile(r"copyright|license|spdx|all rights reserved|^-\*-|^!|^eslint|^pylint|^noqa|^type:|^usr/bin", re.I)


def file_summary(path: Path, text: Optional[str] = None) -> str:
    """One line that says what a file is: Python docstring, first heading of a Markdown file, or the first header comment."""
    try:
        text = text if text is not None else path.read_text(errors="ignore")[:6000]
    except OSError:
        return ""
    ext = path.suffix.lower()
    line = ""
    if ext == ".py":
        try:
            doc = ast.get_docstring(ast.parse(text))
        except SyntaxError:
            doc = None
        line = (doc or "").strip().splitlines()[0] if doc else ""
    elif ext == ".md":
        for raw in text.splitlines():
            s = raw.strip().lstrip("#").strip()
            if s:
                line = s
                break
    elif ext in (".json", ".lock", ".yml", ".yaml", ".toml", ".sql"):
        line = ""
    else:
        for raw in text.splitlines()[:25]:
            if raw.startswith("#!") or not raw.strip():
                continue
            m = _COMMENT.match(raw)
            if not m:
                break
            s = m.group(1).strip(" *=-_#/")
            if s and not _BORING.search(s):
                line = s
                break
    return line[:100]


def _language_mix(files: List[Path]) -> str:
    counts: dict = {}
    for f in files:
        counts[f.suffix.lower().lstrip(".") or "other"] = counts.get(f.suffix.lower().lstrip(".") or "other", 0) + 1
    return ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:4])


def _readme_intro(base: Path) -> str:
    for name in ("README.md", "README.rst", "README.txt", "README"):
        f = base / name
        if f.is_file():
            for raw in f.read_text(errors="ignore")[:3000].splitlines():
                s = raw.strip()
                if s and not s.startswith(("#", "!", "[", "<", "=", "-", "`")):
                    return s[:160]
    return ""


def _dir_purpose(files: List[Path], base: Path, name: str) -> str:
    for cand in (base / name / "__init__.py", base / name / "README.md"):
        if cand.is_file():
            return file_summary(cand)
    return ""


def _file_line(f: Path, root: Path, shown: str) -> str:
    try:
        n = sum(1 for _ in f.open(errors="ignore"))
    except OSError:
        n = 0
    summary = file_summary(f) if f.suffix.lower() in CODE_EXT else ""
    return f"{shown} ({n}l)" + (f" - {summary}" if summary else "")


def _symbols_block(f: Path) -> str:
    syms = symbols_of(f)
    body = "".join(f"\n  {k} {nm}:{ln}" for k, nm, ln in syms[:MAX_SYMBOLS])
    return body + (f"\n  ...+{len(syms) - MAX_SYMBOLS}" if len(syms) > MAX_SYMBOLS else "")


def repo_map(root: Path, max_chars: int = 2500, sub: str = ".", deny=None) -> str:
    """Hierarchical, budgeted map of a project (or of the directory `sub`): what is here, what each file is for, and where
    to zoom in next. Deterministic (sorted), so it keeps the model server's prompt cache valid."""
    base = (root / sub).resolve()
    if not base.exists():
        return f"(no such path: {sub})"
    shown_root = lambda f: str(f.relative_to(root)) if root in f.parents or f == root else str(f)
    if base.is_file():
        return _file_line(base, root, shown_root(base)) + _symbols_block(base)
    files = list(iter_files(base, deny=deny, rel_to=root))
    if not files:
        return "(no source files found)"
    label = "." if base == root else shown_root(base)
    intro = _readme_intro(base)
    entries = [shown_root(f) for f in files if f.name in ENTRY_POINTS][:3]
    head = [f"{label}: {len(files)} files ({_language_mix(files)})" + (f" - {intro}" if intro else "")]
    if entries:
        head.append("entry points: " + ", ".join(entries))
    small = len(files) <= SMALL_PROJECT
    immediate = [f for f in files if f.parent == base]
    subdirs: dict = {}
    for f in files:
        if f.parent != base:
            subdirs.setdefault(f.relative_to(base).parts[0], []).append(f)
    described = files if small else immediate
    body_lines = [_file_line(f, root, shown_root(f) if small else f.name) for f in described]
    dir_lines = []
    if not small:
        for name in sorted(subdirs):
            fs = subdirs[name]
            names = sorted({f.name for f in fs if f.parent == base / name})[:6]
            purpose = _dir_purpose(fs, base, name)
            more = " ..." if len({f.name for f in fs}) > len(names) else ""
            dir_lines.append(f"{name}/  {len(fs)} files" + (f" - {purpose}" if purpose else "") +
                             (f"  [{', '.join(names)}{more}]" if names else ""))
    zoom = ""
    if subdirs and not small:
        biggest = sorted(subdirs, key=lambda n: (-len(subdirs[n]), n))[:4]
        base_rel = "" if base == root else shown_root(base) + "/"
        zoom = "zoom in: " + "  ".join(f'repo_map(path="{base_rel}{n}")' for n in biggest) + "  (then read_file only what matters)"
    core = "\n".join(head + body_lines + dir_lines + ([zoom] if zoom else []))
    if len(core) >= max_chars:
        return core[:max_chars - 40] + "\n[... more; zoom into a subdirectory]"
    # spend the remaining budget on symbols, file by file, in order
    out_lines = list(head)
    budget = max_chars - len(core)
    for f, line in zip(described, body_lines, strict=True):
        block = _symbols_block(f) if f.suffix.lower() in SYMBOL_EXT else ""
        if block and len(block) <= budget:
            budget -= len(block)
            line += block
        out_lines.append(line)
    out_lines += dir_lines + ([zoom] if zoom else [])
    return "\n".join(out_lines)


def find_definitions(root: Path, name: str, deny=None) -> List[str]:
    hits = []
    for p in iter_files(root, deny=deny):
        for kind, nm, ln in symbols_of(p):
            if nm == name or nm.endswith("." + name):
                hits.append(f"{p.relative_to(root)}:{ln}: {kind} {nm}")
    return hits
