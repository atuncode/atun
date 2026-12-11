"""What the project is built with, in a few lines the model reads before it writes code: the versions that are really installed (a model
trained a year ago writes last year's API) and a short "current style" card for each language found. Cheap: a few small file reads, once
per session; nothing is added for languages the project does not use."""
import json
from pathlib import Path
from typing import Dict, List, Optional

KEY_PACKAGES = ("next", "react", "react-dom", "vue", "nuxt", "svelte", "@sveltejs/kit", "astro", "@angular/core", "express", "fastify", "vite",
                "typescript", "tailwindcss", "prisma", "drizzle-orm", "zod", "vitest", "jest", "playwright", "@playwright/test", "eslint")

JS_CARD = ("JS/TS style: ES modules (`import`), `node:` prefixes, async/await (no `.then` chains, no callbacks), `fetch` not axios unless already a dependency, "
           "`?.` and `??`, `structuredClone`, `const` by default, no `var`. TypeScript: strict, `satisfies`, no `any`, `unknown` + narrowing. "
           "React 19: function components, Server Components by default (add 'use client' only where needed), no `forwardRef`/`defaultProps`, "
           "do not fetch data in `useEffect`. Never copy an API from memory for a library listed above: check its docs for THIS version.")
PY_CARD = ("Python style: type hints (`X | None`, `list[str]`), `pathlib` not os.path, f-strings, `dataclass`/pydantic for records, context managers, "
           "`subprocess.run(..., check=True)` with a list (no shell=True), no mutable defaults, no bare `except`, `logging` not print in libraries.")
C_CARD = ("C/C++ style: C: check every return value and buffer size, bounded calls (`snprintf`, `strncat` with care; never gets/strcpy/sprintf), free what you "
          "allocate, `const`, `size_t`. C++ (17/20): RAII and smart pointers (no raw new/delete), `std::string_view`/`std::span`, `std::optional`/`variant`, "
          "range-for and `<algorithm>`, `constexpr`, `nullptr`, `override`. Build with -Wall -Wextra and fix every warning.")
PERL_CARD = ("Perl style: `use v5.36;` (strict, warnings, say, signatures), three-argument `open` with lexical filehandles and `or die`, `my` everywhere, "
             "no bareword filehandles, no `$$` or indirect object syntax, prefer `Path::Tiny` / `JSON::PP` / `Try::Tiny`, `local $_`, taint-aware input handling.")


def _json(p: Path) -> Dict:
    try:
        return json.loads(p.read_text(errors="replace"))
    except (OSError, ValueError):
        return {}


def installed_version(root: Path, name: str, wanted: str) -> str:
    """The version actually in node_modules (that is what runs), else the range from package.json."""
    v = _json(root / "node_modules" / name / "package.json").get("version")
    return str(v) if v else wanted.lstrip("^~")


def _js(root: Path) -> Optional[str]:
    pkg = _json(root / "package.json")
    if not pkg:
        return None
    deps = {**pkg.get("devDependencies", {}), **pkg.get("dependencies", {})}
    found = [f"{n} {installed_version(root, n, str(deps[n]))}" for n in KEY_PACKAGES if n in deps]
    line = "Stack: " + (", ".join(found) if found else "JavaScript project (no framework in package.json)")
    docs = [n for n in ("next", "react", "vue", "nuxt", "svelte", "astro") if (root / "node_modules" / n / "dist" / "docs").is_dir()
            or (root / "node_modules" / n / "docs").is_dir()]
    if docs:
        line += ("\nDocs for these exact versions are inside node_modules: " + ", ".join(f"node_modules/{n}/dist/docs" if (root / "node_modules" / n / "dist" / "docs").is_dir()
                                                                                        else f"node_modules/{n}/docs" for n in docs)
                 + " (read these before the web: they are not out of date)")
    return line + "\n" + JS_CARD


def _py(root: Path) -> Optional[str]:
    marks = ("pyproject.toml", "requirements.txt", "setup.py", "Pipfile", "setup.cfg")
    if not any((root / m).exists() for m in marks):
        return None
    ver = ""
    pp = root / "pyproject.toml"
    if pp.exists():
        for ln in pp.read_text(errors="replace").splitlines():
            if ln.strip().startswith("requires-python"):
                ver = ln.split("=", 1)[1].strip().strip("\"'")
                break
    return f"Python project{' (requires-python ' + ver + ')' if ver else ''}.\n{PY_CARD}"


def _has(root: Path, patterns: List[str], depth: int = 2) -> bool:
    for pat in patterns:
        for d in range(depth + 1):
            if next(root.glob("/".join(["*"] * d + [pat])), None) is not None:
                return True
    return False


def stack_note(root: Path) -> str:
    """The project's stack and the current-style cards, ready for the system prompt ('' when nothing is recognised)."""
    parts = [p for p in (_js(root), _py(root)) if p]
    if (root / "CMakeLists.txt").exists() or (root / "Makefile").exists() or _has(root, ["*.c", "*.cpp", "*.cc", "*.h", "*.hpp"], 1):
        parts.append(C_CARD)
    if (root / "cpanfile").exists() or (root / "Makefile.PL").exists() or _has(root, ["*.pl", "*.pm"], 1):
        parts.append(PERL_CARD)
    return "\n".join(parts)
