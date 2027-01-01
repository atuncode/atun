"""Input hygiene for a terminal: multi-line pastes arrive as ONE message, copied UI chrome is stripped, `/path/like/this` is
not mistaken for a slash command, and files named in the text are pointed out to the agent."""
import os
import re
import select
import sys
from pathlib import Path
from typing import List, Optional

try:                       # line editing, history and (readline >= 8.1) bracketed paste: a paste stays one line buffer
    import readline  # noqa: F401
except ImportError:        # Windows
    pass

KNOWN_COMMANDS = {
    "exit", "quit", "q", "help", "mode", "plan", "status", "cd", "dirs", "jail", "allow", "revoke", "approvals", "permissions", "compact", "rewind",
    "sessions", "resume", "cost", "model", "think", "login", "logout", "quota", "usage", "reset", "test", "fix", "undo", "diff", "todo", "ps", "logs", "stop",
    "build", "script", "lang", "langs", "continue", "restart", "bg", "jobs", "job", "kill", "fg", "tell", "troupe", "show", "save", "load", "run", "restore", "out", "expand", "steps", "verbose", "notes", "tools", "export", "view", "product", "skill", "skills", "diagrams", "verify",
}
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b\[200~|\x1b\[201~|\[20[01]~")
_BORDER = re.compile(r"^\s*[│┃|]\s?|\s?[│┃]\s*$")
_PROMPT = re.compile(r"^\s*(?:\$|>|❯|%)\s+(?=\S)")


def clean_paste(text: str) -> str:
    """What the user meant when they copied from a terminal: no escape codes, no box borders, no shell prompt marks,
    no trailing spaces, at most one blank line in a row."""
    text = _ANSI.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = text.split("\n")
    if len(lines) > 1:
        lines = [_PROMPT.sub("", _BORDER.sub("", l)) if (l.lstrip()[:1] in "│┃|$>❯%" and len(l.strip()) > 1) else l for l in lines]
    lines = [l.rstrip() for l in lines]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def is_command(line: str, extra: frozenset = frozenset()) -> bool:
    """A slash command only when the first word is a known command (built in, or from a skill folder): '/etc/hosts is wrong' and '/tmp' are plain text."""
    if not line.startswith("/") or len(line) < 2:
        return False
    word = line[1:].split(None, 1)[0]
    return word in KNOWN_COMMANDS or word in extra


def looks_like_unknown_command(line: str) -> bool:
    """'/mdoel' (a typo): one short word, not a path on disk, so the user gets a hint instead of an agent turn."""
    if not line.startswith("/") or is_command(line):
        return False
    word = line[1:].split(None, 1)[0] if len(line) > 1 else ""
    return bool(re.fullmatch(r"[a-z]{2,12}", word)) and not Path(line.split()[0]).exists() and " " not in line.strip()


_PATH = re.compile(r"""(?:(?<=\s)|^)(?:~|\.{1,2})?/[^\s'"`<>|;,()]+""")


def mentioned_paths(text: str, base: Path, limit: int = 6) -> List[str]:
    """Existing files named in the text (absolute, ~ or relative with a slash), in order, without duplicates."""
    found: List[str] = []
    for m in _PATH.finditer(text):
        raw = m.group(0).rstrip(".:")
        raw = re.sub(r":\d+(?::\d+)?$", "", raw)                  # file.py:12:3 from a traceback
        p = Path(os.path.expanduser(raw))
        p = p if p.is_absolute() else base / p
        try:
            if p.is_file() and str(p) not in found:
                found.append(str(p))
        except OSError:
            continue
        if len(found) >= limit:
            break
    return found


def with_file_hints(text: str, base: Path) -> str:
    files = mentioned_paths(text, base)
    if not files:
        return text
    return text + "\n\n(Files named above that exist: " + ", ".join(files) + ". Read them before answering.)"


def _drain() -> List[str]:
    """Lines of a paste that the terminal delivered after the first one (no bracketed-paste support)."""
    extra: List[str] = []
    try:
        while select.select([sys.stdin], [], [], 0.04)[0]:
            l = sys.stdin.readline()
            if not l:
                break
            extra.append(l.rstrip("\n"))
    except (OSError, ValueError):
        pass
    return extra


_ESC = re.compile(r"(\x1b\[[0-9;]*m)")


def rl_safe(prompt: str) -> str:
    """Mark colour codes as zero-width for readline (\\001..\\002). Without this readline counts them as visible characters,
    so a line that fills the terminal wraps and redraws wrongly (text typed at the start never reflows to the next row)."""
    if "readline" not in sys.modules:
        return prompt
    return _ESC.sub(lambda m: "\x01" + m.group(1) + "\x02", prompt)


def read_message(prompt: str, first: Optional[str] = None) -> str:
    """One user message: a multi-line paste is joined, then cleaned. Raises EOFError/KeyboardInterrupt like input()."""
    PENDING.clear()
    line = first if first is not None else input(rl_safe(prompt))
    if line.startswith((CYCLE_KEY, EXPAND_KEY, USAGE_KEY)):         # a key macro: hand it to the REPL as it is (str.strip would eat the control char)
        return line
    if first is None and sys.stdin.isatty():
        more = _drain()
        if more:
            line = "\n".join([line] + more)
    return clean_paste(line)


# ---------------------------------------------------------------------- tab completion
def complete(text: str, state: int, buffer: Optional[str] = None) -> Optional[str]:
    """Tab completes slash commands at the start of the line, and file/folder names (with ~ and ./) everywhere else."""
    if buffer is None:
        try:
            buffer = sys.modules["readline"].get_line_buffer()
        except (KeyError, AttributeError):
            buffer = text
    if buffer.startswith("/") and " " not in buffer:
        options = ["/" + c for c in sorted(KNOWN_COMMANDS - {"q", "quit"}) if ("/" + c).startswith(text)]
    else:
        import glob
        pattern = os.path.expanduser(text) + "*"
        options = []
        for p in sorted(glob.glob(pattern))[:200]:
            shown = p if not text.startswith("~") else "~" + p[len(os.path.expanduser("~")):]
            options.append(shown + ("/" if os.path.isdir(p) else ""))
    return options[state] if state < len(options) else None


def install_completion() -> bool:
    rl = sys.modules.get("readline")
    if rl is None or not sys.stdin.isatty():
        return False
    rl.set_completer(complete)
    rl.set_completer_delims(" \t\n")
    rl.parse_and_bind("tab: complete")
    return True


# ---------------------------------------------------------------------- the mode key
CYCLE_KEY = "\x1d"          # a control character the key macro puts in front of the line; it never occurs when typing
EXPAND_KEY = "\x1e"         # Ctrl+O: expand the steps of the last turn (same trick: the macro submits the line with this in front)
USAGE_KEY = "\x1f"           # Ctrl+U: the usage screen


def bind_mode_key() -> bool:
    """Shift+Tab, Alt+M and Alt+Tab submit the line with CYCLE_KEY in front, so the REPL can change mode and give the typed text back.
    (Alt+Tab only reaches the terminal where the window manager does not take it; Shift+Tab and Alt+M always do.)"""
    rl = sys.modules.get("readline")
    if rl is None or not sys.stdin.isatty():
        return False
    for seq in (r"\e[Z", r"\em", r"\e\t", r"\e[27;5;9~", r"\e[9;5u"):
        rl.parse_and_bind(f'"{seq}": "\\C-a\\C-v\\C-]\\C-m"')
    rl.parse_and_bind('"\\C-o": "\\C-a\\C-v\\C-^\\C-m"')             # Ctrl+O
    rl.parse_and_bind('"\\C-u": "\\C-a\\C-v\\C-_\\C-m"')             # Ctrl+U
    return True


PENDING: dict = {}          # text for the docked box's own editor to start with (the readline hook below serves the inline prompt)


def clear_prefill_hook() -> None:
    """Drop a prefill hook nobody consumed: it would otherwise fire in the NEXT input() of any kind (a question, a menu)."""
    rl = sys.modules.get("readline")
    if rl is not None:
        try:
            rl.set_pre_input_hook(None)
        except Exception:
            pass


_ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|O.)")


def drain_typeahead() -> str:
    """Whatever the person typed that nobody has read yet (typed while the agent worked, or in the instant between the input box closing and a question
    opening). '' without a terminal. Taken out of the terminal so it cannot land in a question's line; the caller keeps it for the person's box."""
    if not sys.stdin.isatty():
        return ""
    try:
        import termios
        import tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
    except Exception:
        return ""
    data = b""
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        while select.select([fd], [], [], 0)[0]:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            data += chunk
    except Exception:
        pass
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except Exception:
            pass
    text = _ANSI.sub("", data.decode("utf-8", "ignore"))
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()


class parked_text:
    """Around a question (`allow? y/n`): the words the person was typing for the agent are taken OUT of the way (the readline prefill, the pending box text and
    anything typed ahead), so the question starts on an empty line, and are put back for their box when the question is over. Words typed AS the question was
    being answered (a message that is not an answer) are kept as well."""

    def __enter__(self) -> "parked_text":
        self.text = " ".join(x for x in (PENDING.pop("text", ""), drain_typeahead()) if x).strip()
        clear_prefill_hook()
        return self

    def __exit__(self, *exc) -> bool:
        merged = " ".join(x for x in (self.text, PENDING.pop("text", "")) if x).strip()
        if merged:
            prefill(merged)
        return False


def answer_or_park(typed: str, valid: set) -> str:
    """The text typed at a yes/no question. Only a bare choice is an answer. Anything else is a message to the agent: it is kept for the person's box and the
    question is asked again ('?'). A word is NEVER taken out of a sentence: 'use option a' must not mean 'always allow'."""
    t = typed.strip().lower()
    if t == "" or t in valid:
        return t
    words = t.split()
    if len(words) <= 2 and words[0] in ("y", "yes", "n", "no") and valid & {words[0]}:      # "yes please", "no thanks": a plain yes or no with a polite word
        return words[0]
    if len(words) == 1 and len(t) <= 12:
        return t                                                                           # one stray word: the caller says it is not a choice
    PENDING["text"] = (PENDING.get("text", "") + " " + typed.strip()).strip()
    from atun.ui.render import dim
    print(dim("    (that looked like a message to the agent: kept in your box; answer the question first)"))
    return "?"


def prefill(text: str) -> None:
    """Put `text` back into the next input line (used after a mode change so nothing the user typed is lost)."""
    if text:
        PENDING["text"] = text
    rl = sys.modules.get("readline")
    if rl is None or not text:
        return

    def hook() -> None:
        rl.insert_text(text)
        rl.redisplay()
        rl.set_pre_input_hook(None)
    rl.set_pre_input_hook(hook)
