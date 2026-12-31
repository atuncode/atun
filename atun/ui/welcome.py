"""The welcome screen: an ASCII tuna ("atun" is tuna in Spanish), a greeting, and one line of facts. No tables."""
import getpass
import random
import time
from pathlib import Path
from typing import Optional

from atun import __version__
from atun.ui.render import blue, bold, cyan, dim, green, yellow

WORDS = "ATUNSARDINABOQUERONLUBINA"       # the fish is drawn with the names of fish, letters packed without spaces
BODY, TAIL, HALF = 37, 11, 6              # body length, tail length, rows above/below the centre line


def _mask() -> list:
    """Rows of booleans: a long tuna facing left, tapered snout, forked tail on the right."""
    import math
    rows = []
    for y in range(-HALF, HALF + 1):
        row = []
        for x in range(BODY + TAIL):
            if x < BODY:
                h = (HALF - 0.4) * math.sin(math.pi * (x + 2.5) / (BODY + 5)) ** 0.75
                row.append(abs(y) <= h)
            else:
                t = x - BODY                                  # 0..TAIL-1 along the tail
                centre = 0.6 + t * 0.5                         # each lobe is a band that moves away from the axis
                row.append(abs(y) <= 1 if t < 2 else abs(abs(y) - centre) <= 1.1 and abs(y) >= 1)
        rows.append(row)
    return rows


def tuna_lines(color: bool = True) -> list:
    """The tuna as text lines (with colour when asked): dark blue back, light belly, yellow eye."""
    lines = []
    for r, row in enumerate(_mask()):
        y = r - HALF
        chars = []
        for x, on in enumerate(row):
            if not on:
                chars.append(" ")
                continue
            c = WORDS[(x + r * 7) % len(WORDS)]
            if color and (x, y) == (6, -1):
                c = yellow("@")
            chars.append(c)
        line = "".join(chars).rstrip()
        lines.append((blue if y <= 0 else cyan)(line) if color and "\x1b" not in line else line)
    return lines


TUNA = tuna_lines(color=False)
LINES = [
    "Let's catch some bugs.", "Fresh water, fresh code.", "Ready to hook a big refactor?",
    "The sea of code is calm today.", "Let's reel in that failing test.", "Swim fast, ship faster.",
    "Something's fishy in the code? Let's find it.", "Plenty of fish in the repo.",
]


def greeting(now: Optional[float] = None, user: Optional[str] = None) -> str:
    h = time.localtime(now or time.time()).tm_hour
    part = "Good morning" if 5 <= h < 12 else "Good afternoon" if 12 <= h < 18 else "Good evening" if h < 22 else "Good night"
    try:
        who = user if user is not None else getpass.getuser()
    except Exception:
        who = ""
    return f"{part}{', ' + who if who else ''}!"


def home_short(p: Path) -> str:
    s = str(p)
    h = str(Path.home())
    return "~" + s[len(h):] if s.startswith(h) else s


def welcome(root: Path, mode: str, provider: str, model_line: str, tool_count: int = 0, now: Optional[float] = None,
            seed: Optional[int] = None) -> str:
    quip = random.Random(seed if seed is not None else int(time.time()) // 60).choice(LINES)
    art = ["  " + l for l in tuna_lines(color=True)]
    head = "  " + bold(blue("atun")) + dim(" · ") + bold(greeting(now)) + "  " + quip
    sub = "  " + dim(f"atun {__version__} · {tool_count} tools" if tool_count else f"atun {__version__}")
    facts = ("  " + dim("model  ") + bold(model_line) + dim("  (" + provider + ")" if provider not in model_line.lower() else "") + "\n"
             "  " + dim("mode   ") + green(mode) + dim(" · ") + home_short(root))
    return "\n" + "\n".join(art) + "\n\n" + head + "\n" + sub + "\n" + facts + "\n\n" + key_guide(provider) + "\n"


def key_guide(provider: str) -> str:
    """The keys and commands people reach for most, in three aligned columns that fit 80: keys, screen, commands."""
    fourth = ("Ctrl+U", "usage") if provider == "deepseek" else ("Ctrl+A/E", "line ends")
    rows = ((("Shift+Tab", "change mode"), ("Ctrl+O", "step details"), ("/help", "all commands")),
            (("Alt+Enter", "new line"), fourth, ("/model", "switch model")),
            (("Ctrl+C", "clear · stop"), ("↑ ↓", "history"), ("/fix", "fix tests")),
            (("Ctrl+D", "exit"), ("Tab", "complete"), ("/quota", "API limits")))
    lines = []
    for row in rows:
        cells = [cyan(f"{key:<10}") + dim(f"{what:<14}") for key, what in row]
        lines.append("  " + "  ".join(cells).rstrip())
    return "\n".join(lines) + "\n" + dim("  or just ask me anything in plain language")


def logo_svg(width: int = 900) -> str:
    """The tuna as an SVG logo: the same shape and letters as the terminal banner, set in monospace type (dark blue back, light blue belly,
    a yellow eye) with the word mark underneath. Used by the documentation; generated from the code so the two never drift apart."""
    from html import escape
    mask = _mask()
    cols = len(mask[0])
    cw, lh = 9.6, 17.0
    w, h = cols * cw + 40, len(mask) * lh + 120
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w:.0f} {h:.0f}" width="{width}" role="img" aria-label="atun">',
           '<rect width="100%" height="100%" fill="white"/>',
           '<g font-family="DejaVu Sans Mono, Menlo, Consolas, monospace" font-size="15" font-weight="bold" text-anchor="middle">']
    for r, row in enumerate(mask):
        y = r - HALF
        for x, on in enumerate(row):
            if not on:
                continue
            ch = WORDS[(x + r * 7) % len(WORDS)]
            fill = "#1F4E9A" if y < 0 else "#2E7BD6" if y == 0 else "#6FB1F0"
            if (x, y) == (6, -1):
                ch, fill = "@", "#F2B01E"
            out.append(f'<text x="{20 + x * cw + cw / 2:.1f}" y="{30 + r * lh:.1f}" fill="{fill}">{escape(ch)}</text>')
    out.append("</g>")
    out.append(f'<text x="{w / 2:.0f}" y="{h - 52:.0f}" font-family="Helvetica, Arial, sans-serif" font-size="46" font-weight="bold" '
               f'text-anchor="middle" fill="#1F4E9A">atun</text>')
    out.append(f'<text x="{w / 2:.0f}" y="{h - 22:.0f}" font-family="Helvetica, Arial, sans-serif" font-size="15" text-anchor="middle" '
               f'fill="#5A6B7F">local-first coding agent</text></svg>')
    return "\n".join(out)
