"""Linters/type-checkers and formatters per language. Tables of fixed argv templates; tools are found in the project's own
virtualenv / node_modules first, then on PATH. Formatters work stdin -> stdout so callers can diff, approve and undo."""
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class Tool:
    name: str                       # executable
    argv: Tuple[str, ...]           # arguments; {file} = path relative to root, {abs} = absolute path
    needs: Tuple[str, ...] = ()     # project files of which at least one must exist (config-gated tools); () = always
    unless: Tuple[str, ...] = ()    # skipped when one of these exists (the project has its own settings: those win)
    ok_codes: Tuple[int, ...] = (0,)
    warns: bool = False             # prints warnings yet exits 0 (compilers): show output even on success
    slow: bool = False              # whole-project work (type checkers, cargo, go vet): skipped in fast mode


# diagnostics: every applicable tool runs
DIAG: Dict[str, List[Tool]] = {
    ".py": [Tool("ruff", ("check", "--no-fix", "--output-format=concise", "{file}")),
            Tool("mypy", ("--no-error-summary", "--hide-error-context", "{file}"), needs=("mypy.ini", ".mypy.ini", "setup.cfg", "pyproject.toml"), slow=True)],
    ".js": [Tool("eslint", ("--format=unix", "{file}"), needs=("eslint.config.js", "eslint.config.mjs", ".eslintrc", ".eslintrc.json", ".eslintrc.js"))],
    ".ts": [Tool("tsc", ("--noEmit", "--pretty", "false"), needs=("tsconfig.json",), slow=True),
            Tool("eslint", ("--format=unix", "{file}"), needs=("eslint.config.js", "eslint.config.mjs", ".eslintrc", ".eslintrc.json"))],
    ".go": [Tool("go", ("vet", "./..."), needs=("go.mod",), slow=True)],
    ".rs": [Tool("cargo", ("clippy", "--quiet", "--message-format=short"), needs=("Cargo.toml",), slow=True)],
    ".sh": [Tool("shellcheck", ("--format=gcc", "{file}"))],
    ".c": [Tool("gcc", ("-fsyntax-only", "-Wall", "-Wextra", "-Wpedantic", "-Wshadow", "-Wformat=2", "{file}"), warns=True),
           Tool("cppcheck", ("--enable=warning,performance,portability", "--quiet", "--template=gcc", "{file}"), warns=True),
           Tool("clang-tidy", ("--quiet", "-checks=-*,bugprone-*,cert-*,clang-analyzer-*", "{file}", "--"), unless=(".clang-tidy",), warns=True, slow=True)],
    ".cpp": [Tool("g++", ("-fsyntax-only", "-Wall", "-Wextra", "-Wpedantic", "-Wshadow", "-std=c++20", "{file}"), warns=True),
             Tool("cppcheck", ("--enable=warning,performance,portability", "--quiet", "--template=gcc", "--language=c++", "{file}"), warns=True),
             Tool("clang-tidy", ("--quiet", "-checks=-*,bugprone-*,modernize-*,performance-*,clang-analyzer-*,-modernize-use-trailing-return-type", "{file}", "--", "-std=c++20"),
                  unless=(".clang-tidy",), warns=True, slow=True)],
    ".pl": [Tool("perl", ("-wc", "{file}")),
            Tool("perlcritic", ("--severity", "3", "--quiet", "--verbose", "%f:%l: %m (%p)\\n", "{file}"), unless=(".perlcriticrc",))],
    ".json": [Tool("python3", ("-m", "json.tool", "{file}", "/dev/null"))],
    ".tf": [Tool("terraform", ("validate", "-no-color"), needs=(".terraform",), slow=True)],
}
for _alias, _base in ((".tsx", ".ts"), (".jsx", ".js"), (".mjs", ".js"), (".cc", ".cpp"), (".h", ".c"), (".hpp", ".cpp"), (".pm", ".pl")):
    DIAG[_alias] = DIAG[_base]

# formatters: stdin -> stdout
FORMAT: Dict[str, List[Tool]] = {
    ".py": [Tool("ruff", ("format", "--stdin-filename", "{file}", "-")), Tool("black", ("-q", "-"))],
    ".js": [Tool("prettier", ("--stdin-filepath", "{file}"))],
    ".ts": [Tool("prettier", ("--stdin-filepath", "{file}"))],
    ".json": [Tool("prettier", ("--stdin-filepath", "{file}"))],
    ".md": [Tool("prettier", ("--stdin-filepath", "{file}"))],
    ".yml": [Tool("prettier", ("--stdin-filepath", "{file}"))],
    ".go": [Tool("gofmt", ())],
    ".rs": [Tool("rustfmt", ("--emit", "stdout", "--edition", "2021"))],
    ".c": [Tool("clang-format", ("--assume-filename={file}",))],
    ".cpp": [Tool("clang-format", ("--assume-filename={file}",))],
    ".sh": [Tool("shfmt", ())],
    ".pl": [Tool("perltidy", ("-st", "-se"))],
    ".tf": [Tool("terraform", ("fmt", "-"))],
}
for _alias, _base in ((".tsx", ".ts"), (".jsx", ".js"), (".mjs", ".js"), (".yaml", ".yml"), (".cc", ".cpp"), (".h", ".c"), (".hpp", ".cpp"), (".pm", ".pl")):
    FORMAT[_alias] = FORMAT[_base]


def locate(root: Path, name: str) -> Optional[str]:
    for d in (".venv/bin", "venv/bin", "node_modules/.bin"):
        p = root / d / name
        if p.exists():
            return str(p)
    own = Path(sys.executable).parent / name                   # tools installed next to atun itself
    return str(own) if own.exists() else shutil.which(name)


def _argv(root: Path, tool: Tool, rel: str) -> Optional[List[str]]:
    exe = locate(root, tool.name)
    if not exe:
        return None
    args = [a.replace("{file}", rel).replace("{abs}", str(root / rel)) for a in tool.argv]
    if tool.name == "ruff" and tool.argv[:1] == ("check",) and not _has_ruff_settings(root):
        args.insert(1, RUFF_MODERN)                         # a project without ruff settings gets the modern-Python rules; one with settings keeps its own
    return [exe] + args


def _gated(root: Path, tool: Tool) -> bool:
    if tool.unless and any((root / n).exists() for n in tool.unless):
        return False
    return not tool.needs or any((root / n).exists() for n in tool.needs)


RUFF_MODERN = "--extend-select=UP,B,SIM,PTH,C4,RUF"          # outdated idioms (pyupgrade), likely bugs, pathlib, comprehensions


def _has_ruff_settings(root: Path) -> bool:
    if any((root / n).exists() for n in ("ruff.toml", ".ruff.toml")):
        return True
    pp = root / "pyproject.toml"
    try:
        return pp.exists() and "[tool.ruff" in pp.read_text(errors="replace")
    except OSError:
        return False


def diagnose(root: Path, rel: str, timeout: int = 90, fast: bool = False) -> Tuple[str, List[str]]:
    """(report, tools_run). Report is '' when everything ran clean."""
    ext = Path(rel).suffix.lower()
    ran, chunks = [], []
    for t in DIAG.get(ext, []):
        if not _gated(root, t) or (fast and t.slow):
            continue
        argv = _argv(root, t, rel)
        if argv is None:
            continue
        try:
            r = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            chunks.append(f"[{t.name}] timed out after {timeout}s")
            ran.append(t.name)
            continue
        ran.append(t.name)
        out = (r.stdout + r.stderr).strip()
        if (r.returncode not in t.ok_codes or t.warns) and out:
            chunks.append(f"[{t.name}]\n{out}")
        elif r.returncode not in t.ok_codes:
            chunks.append(f"[{t.name}] exit {r.returncode}")
    return "\n\n".join(chunks), ran


def format_text(root: Path, rel: str, text: str, timeout: int = 60) -> Tuple[Optional[str], str]:
    """(formatted_text, tool_name) using the first available formatter; (None, reason) when none applies or it failed."""
    ext = Path(rel).suffix.lower()
    tried = []
    for t in FORMAT.get(ext, []):
        if not _gated(root, t):
            continue
        argv = _argv(root, t, rel)
        if argv is None:
            tried.append(t.name)
            continue
        try:
            r = subprocess.run(argv, cwd=root, input=text, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, f"{t.name} timed out"
        if r.returncode != 0:
            return None, f"{t.name} failed: {(r.stderr or r.stdout).strip()[:400]}"
        return r.stdout, t.name
    return None, "no formatter installed for " + (ext or "this file") + (f" (looked for {', '.join(tried)})" if tried else "")
