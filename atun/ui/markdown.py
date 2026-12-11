"""Markdown in the terminal: headings, emphasis, lists, quotes, tables, links and highlighted code blocks (via rich).
Plain text passes through untouched when output is not a terminal, so pipes and tests see the raw Markdown."""
import io
import re
import sys

from atun.ui.render import width as term_width

_LOOKS_LIKE_MD = re.compile(r"(^#{1,6}\s)|(\*\*[^*]+\*\*)|(^\s*[-*]\s)|(^\s*\d+\.\s)|(```)|(^\s*\|.+\|\s*$)|(`[^`]+`)|(\[[^\]]+\]\([^)]+\))", re.M)


def looks_like_markdown(text: str) -> bool:
    return bool(_LOOKS_LIKE_MD.search(text))


def render_markdown(text: str, color: bool = None, width: int = 0) -> str:  # type: ignore[assignment]
    """The text as styled terminal output. With color=None, styles only when stdout is a terminal."""
    if color is None:
        color = sys.stdout.isatty()
    if not color or not text.strip():
        return text
    try:
        from rich.console import Console
        from rich.markdown import Markdown
        buf = io.StringIO()
        Console(file=buf, force_terminal=True, color_system="standard", width=width or min(term_width(), 100),
                legacy_windows=False).print(Markdown(text, code_theme="ansi_dark", hyperlinks=False))
        return buf.getvalue().rstrip("\n")
    except Exception:                                 # rendering is cosmetic: never lose the text
        return text


_NUMBERED = re.compile(r"^\s*\d+\t", re.M)


def strip_line_numbers(text: str) -> str:
    """read_file output ('12<TAB>line') back to the plain file text."""
    return _NUMBERED.sub("", text)
