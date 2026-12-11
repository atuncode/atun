"""Terminal colors (disabled automatically when stdout is not a TTY)."""
import sys

_TTY = sys.stdout.isatty()
_c = lambda code: (lambda s: f"\033[{code}m{s}\033[0m" if _TTY else s)
dim, green, red, yellow, cyan, bold, blue = _c("2"), _c("32"), _c("31"), _c("33"), _c("36"), _c("1"), _c("1;34")


def width() -> int:
    import shutil
    return max(60, min(shutil.get_terminal_size((100, 24)).columns, 110))


def _visible(s: str) -> int:
    import re
    return len(re.sub(r"\033\[[0-9;]*m", "", s))


def _wrap(text: str, w: int) -> list:
    import textwrap
    return textwrap.wrap(text, w) or [""]


def table(rows: list, headers: tuple = (), max_width: int = 0, color=lambda s: s) -> str:
    """Box-drawn table; the last column wraps to fit the terminal. Cells may contain ANSI colors."""
    max_width = max_width or width()
    cols = len(rows[0]) if rows else len(headers)
    allrows = ([tuple(headers)] if headers else []) + [tuple(r) for r in rows]
    fixed = [max(_visible(str(r[i])) for r in allrows) for i in range(cols)]
    room = max_width - sum(fixed[:-1]) - 3 * cols - 1
    fixed[-1] = max(10, min(fixed[-1], room))
    line = lambda l, m, r: color(l + m.join("─" * (w + 2) for w in fixed) + r)  # noqa: E731
    out = [line("┌", "┬", "┐")]
    for n, r in enumerate(allrows):
        wrapped = [_wrap(str(c), fixed[i]) if i == cols - 1 and _visible(str(c)) > fixed[i] else [str(c)] for i, c in enumerate(r)]
        for k in range(max(len(w) for w in wrapped)):
            cells = [(w[k] if k < len(w) else "") for w in wrapped]
            out.append(color("│") + color("│").join(" " + c + " " * (fixed[i] - _visible(c) + 1) for i, c in enumerate(cells)) + color("│"))
        if headers and n == 0:
            out.append(line("├", "┼", "┤"))
    out.append(line("└", "┴", "┘"))
    return "\n".join(out)


def clear_screen() -> None:
    """Start on a fresh screen (the welcome takes it); everything after scrolls normally."""
    if _TTY:
        sys.stdout.write("\033[2J\033[3J\033[H")
        sys.stdout.flush()
