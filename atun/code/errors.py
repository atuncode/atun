"""Attach the real source lines around file:line locations found in failing output (tracebacks, compiler errors)."""
import re
from pathlib import Path
from typing import List, Tuple

_PATTERNS = [
    re.compile(r'File "([^"]+)", line (\d+)'),                         # python
    re.compile(r"-->\s+([^\s:]+):(\d+):\d+"),                           # rustc
    re.compile(r"^([^\s:()]+\.[A-Za-z]{1,4}):(\d+)(?::\d+)?[:\s]", re.M),  # gcc/clang/go/tsc
    re.compile(r"\(?((?:/|[A-Za-z]:\\)[^\s():]+):(\d+):\d+\)?"),       # node
    re.compile(r" at (\S+) line (\d+)"),                                # perl
]


def locations(output: str) -> List[Tuple[str, int]]:
    seen, out = set(), []
    for rx in _PATTERNS:
        for m in rx.finditer(output):
            key = (m.group(1), int(m.group(2)))
            if key not in seen:
                seen.add(key)
                out.append(key)
    if "Traceback (most recent call last)" in output:   # innermost frames are last in Python
        out = out[::-1]
    return out


def enrich(output: str, root: Path, max_locs: int = 3, ctx: int = 4) -> str:
    """Return `output` plus a 'source context' block for up to max_locs in-project locations."""
    blocks, root = [], root.resolve()
    for path, line in locations(output):
        f = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
        try:
            if root not in f.parents or not f.is_file():
                continue
            src = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        lo, hi = max(line - ctx, 1), min(line + ctx, len(src))
        body = "\n".join(f"{'>' if i == line else ' '} {i}\t{src[i - 1]}" for i in range(lo, hi + 1))
        blocks.append(f"--- {f.relative_to(root)}:{line} ---\n{body}")
        if len(blocks) >= max_locs:
            break
    return output + ("\n\n[source context for the failing locations]\n" + "\n".join(blocks) if blocks else "")
