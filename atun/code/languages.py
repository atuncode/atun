"""Language registry. Each language = how to (optionally) syntax-check, (optionally) build, and run.

Command templates use {src} (source file name) and {bin} (absolute path of the built binary).
Adding a language = adding one entry here.
"""
import shutil
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional

EXE = ".exe" if sys.platform == "win32" else ""


@dataclass(frozen=True)
class Lang:
    name: str
    ext: str
    tool: str                          # executable that must exist (availability check)
    run: tuple                         # argv template
    hints: str
    check: Optional[tuple] = None      # fast syntax check (optional)
    build: Optional[tuple] = None      # compile step (optional)
    filename: Optional[str] = None     # fixed source name (Java needs Main.java)
    aliases: tuple = ()
    mem_limit: bool = True             # RLIMIT_AS breaks JIT/GC runtimes (go, node, java)
    env: Dict[str, str] = field(default_factory=dict)

    @property
    def fence(self) -> str:
        return self.name

    @property
    def src_name(self) -> str:
        return self.filename or f"main{self.ext}"

    @property
    def available(self) -> bool:
        return shutil.which(self.tool) is not None


PY = sys.executable
LANGS: Dict[str, Lang] = {l.name: l for l in [
    Lang("python", ".py", PY, (PY, "{src}"), check=(PY, "-m", "py_compile", "{src}"), aliases=("py", "python3"),
         hints="Python 3, standard library unless the task names a package. Type hints, `if __name__ == \"__main__\":`."),
    Lang("perl", ".pl", "perl", ("perl", "{src}"), check=("perl", "-c", "{src}"), aliases=("pl", "perl5"),
         hints="Perl 5 with `use strict; use warnings;`. Core modules unless a CPAN module is named. Three-arg open, lexical filehandles."),
    Lang("bash", ".sh", "bash", ("bash", "{src}"), check=("bash", "-n", "{src}"), aliases=("sh", "shell"),
         hints="Bash with `set -euo pipefail`. Quote variables. Prefer POSIX tools available on Linux/macOS."),
    Lang("c", ".c", "gcc", ("{bin}",), build=("gcc", "-std=c17", "-Wall", "-Wextra", "-O1", "-o", "{bin}", "{src}", "-lm"),
         hints="C17, only the C standard library (+ libm). Check every allocation/return value; free what you allocate; no UB."),
    Lang("cpp", ".cpp", "g++", ("{bin}",), build=("g++", "-std=c++20", "-Wall", "-Wextra", "-O1", "-o", "{bin}", "{src}"),
         aliases=("c++", "cc", "cxx"),
         hints="C++20, standard library only. RAII, no raw owning pointers, no UB."),
    Lang("go", ".go", "go", ("{bin}",), build=("go", "build", "-o", "{bin}", "{src}"), mem_limit=False,
         hints="Go, standard library only, single `package main`. Handle every error explicitly.",
         aliases=("golang",)),
    Lang("rust", ".rs", "rustc", ("{bin}",), build=("rustc", "--edition", "2021", "-O", "-o", "{bin}", "{src}"),
         aliases=("rs",), hints="Rust 2021, std only (single file, no cargo). No `unwrap()` on fallible input; use Result."),
    Lang("java", ".java", "javac", ("java", "-cp", ".", "Main"), build=("javac", "Main.java"), filename="Main.java",
         mem_limit=False, hints="Java 17+, public class named `Main` with `public static void main`. JDK standard library only."),
    Lang("javascript", ".js", "node", ("node", "{src}"), check=("node", "--check", "{src}"), mem_limit=False,
         aliases=("js", "node", "nodejs"),
         hints="Node.js (CommonJS, built-in modules only). Handle promise rejections; exit non-zero on failure."),
    Lang("ruby", ".rb", "ruby", ("ruby", "{src}"), check=("ruby", "-c", "{src}"), aliases=("rb",),
         hints="Ruby 3, standard library only."),
    Lang("php", ".php", "php", ("php", "{src}"), check=("php", "-l", "{src}"),
         hints="PHP 8 CLI, `declare(strict_types=1);`, no web server."),
]}
_ALIASES = {a: l.name for l in LANGS.values() for a in l.aliases}


def get_lang(name: str) -> Lang:
    key = (name or "").strip().lower()
    key = _ALIASES.get(key, key)
    if key not in LANGS:
        raise ValueError(f"Unsupported language '{name}'. Choose: {', '.join(LANGS)}")
    return LANGS[key]


def by_extension(path: str) -> Optional[Lang]:
    p = path.lower()
    for l in LANGS.values():
        if p.endswith(l.ext) or (l.name == "perl" and p.endswith(".pm")):
            return l
    return None


def available() -> List[str]:
    return [n for n, l in LANGS.items() if l.available]


def expand(template: tuple, src: str, binpath: str) -> list:
    return [a.replace("{src}", src).replace("{bin}", binpath) for a in template]
