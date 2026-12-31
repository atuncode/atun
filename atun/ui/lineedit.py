"""The line editor behind the docked input box: wraps long text over several rows (the box grows with it), multi-line messages, history,
word movement, bracketed paste, tab completion. Pure logic (no terminal I/O) so it can be tested; `Dock` does the drawing.

Keys:  Enter send · Alt+Enter / Ctrl+J / `\\`+Enter new line · ←→↑↓ move (↑↓ browse history from the first/last row) · Home/End or Ctrl+A/E
line start/end · Alt+←/→ or Alt+B/F word · Backspace/Delete · Ctrl+W word back · Ctrl+K to end of line · Ctrl+U usage screen ·
Tab complete · Ctrl+C clears (twice on an empty box exits) · Ctrl+D delete / exit on an empty box · Shift+Tab, Alt+M mode · Ctrl+O expand steps."""
import codecs
import re
import unicodedata
from typing import Callable, List, Optional, Tuple

INDENT = 2                         # "❯ " on the first row, two spaces on the others
Event = Tuple[str, str]


def cell_width(ch: str) -> int:
    if unicodedata.combining(ch) or ch in ("‍", "️", "​"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(s: str) -> int:
    return sum(cell_width(c) for c in s)


def wrap(text: str, width: int) -> List[Tuple[int, int]]:
    """The visual rows of `text` as (start, end) index pairs, end exclusive. Lines break at the last space that fits (else mid-word); the last
    column is never used, so the cursor always has a cell. A newline starts a new row; an empty line is an empty row."""
    avail = max(width - INDENT - 1, 4)
    rows: List[Tuple[int, int]] = []
    pos = 0
    for logical in text.split("\n"):
        end_l = pos + len(logical)
        s = pos
        if s == end_l:
            rows.append((s, s))
        while s < end_l:
            w, j, last_space = 0, s, -1
            while j < end_l and w + cell_width(text[j]) <= avail:
                if text[j] == " ":
                    last_space = j
                w += cell_width(text[j])
                j += 1
            if j < end_l and last_space > s:
                j = last_space + 1
            if j == s:
                j = s + 1
            rows.append((s, j))
            s = j
        pos = end_l + 1
    return rows


def locate(text: str, cur: int, rows: List[Tuple[int, int]]) -> Tuple[int, int]:
    """(row, column in cells) of the cursor; the column includes the indent."""
    r = max((i for i, (s, e) in enumerate(rows) if s <= cur <= e), default=len(rows) - 1)
    return r, INDENT + text_width(text[rows[r][0]:cur])


class KeyParser:
    """Bytes from the terminal -> events: ('char', 'a'), ('key', 'enter'|'left'|...), ('paste', text)."""

    CSI_KEYS = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end", "Z": "shift-tab"}
    TILDE = {"1": "home", "7": "home", "4": "end", "8": "end", "3": "delete", "5": "pgup", "6": "pgdn"}
    CTRL = {"\r": "enter", "\n": "newline", "\x7f": "backspace", "\x08": "backspace", "\t": "tab", "\x01": "home", "\x02": "left", "\x03": "ctrl-c",
            "\x04": "ctrl-d", "\x05": "end", "\x06": "right", "\x0b": "kill-eol", "\x0c": "redraw", "\x0e": "down-hist", "\x0f": "ctrl-o",
            "\x10": "up-hist", "\x15": "ctrl-u", "\x17": "kill-word"}
    ALT = {"b": "word-left", "f": "word-right", "m": "alt-m", "d": "delete-word", "\r": "newline", "\n": "newline", "\x7f": "kill-word",
           "\x08": "kill-word", "\t": "alt-tab"}

    def __init__(self) -> None:
        self.dec = codecs.getincrementaldecoder("utf-8")("replace")
        self.pending = ""
        self.paste: Optional[List[str]] = None

    def feed(self, data: bytes, idle: bool = False) -> List[Event]:
        """`idle` = nothing more arrived for a moment, so a lone ESC is the Escape key."""
        self.pending += self.dec.decode(data)
        out: List[Event] = []
        s = self.pending
        i = 0
        while i < len(s):
            if self.paste is not None:
                end = s.find("\x1b[201~", i)
                if end < 0:
                    self.paste.append(s[i:])
                    i = len(s)
                    break
                self.paste.append(s[i:end])
                out.append(("paste", "".join(self.paste).replace("\r\n", "\n").replace("\r", "\n")))
                self.paste = None
                i = end + 6
                continue
            c = s[i]
            if c == "\x1b":
                m = re.match(r"\x1b\[([0-9;?]*)([A-Za-z~])", s[i:])
                if m:
                    params, final = m.group(1), m.group(2)
                    i += m.end()
                    if params == "200" and final == "~":
                        self.paste = []
                    elif (params, final) in (("27;5;9", "~"), ("9;5", "u")):       # Ctrl+Tab, from the terminals that send it at all
                        out.append(("key", "shift-tab"))
                    elif final == "~":
                        key = self.TILDE.get(params.split(";")[0])
                        if key:
                            out.append(("key", key))
                    elif final in "CD" and (";5" in params or ";3" in params):
                        out.append(("key", "word-right" if final == "C" else "word-left"))
                    elif final in self.CSI_KEYS:
                        out.append(("key", self.CSI_KEYS[final]))
                    continue
                m = re.match(r"\x1bO([A-Za-z])", s[i:])
                if m:
                    i += 3
                    if m.group(1) in self.CSI_KEYS:
                        out.append(("key", self.CSI_KEYS[m.group(1)]))
                    continue
                if len(s) - i >= 2 and s[i + 1] != "[" and s[i + 1] != "O":
                    out.append(("key", self.ALT.get(s[i + 1], "ignore")))
                    i += 2
                    continue
                if idle and len(s) - i == 1:
                    out.append(("key", "esc"))
                    i += 1
                    continue
                break                                              # an incomplete sequence: wait for the rest
            i += 1
            if c in self.CTRL:
                out.append(("key", self.CTRL[c]))
            elif c >= " ":
                out.append(("char", c))
        self.pending = s[i:]
        return out


WORD = re.compile(r"\w")


class Editor:
    """The text being typed and everything that edits it. `apply(event)` returns None, or what to do: 'submit', 'eof', 'interrupt',
    'cycle' (Shift+Tab / Alt+M), 'expand' (Ctrl+O),
    'usage' (Ctrl+U)."""

    def __init__(self, history: Optional[List[str]] = None, text: str = "",
                 complete: Optional[Callable[[str, int, str], Optional[str]]] = None) -> None:
        self.text, self.cur = text, len(text)
        self.history = history if history is not None else []
        self.hist_i = len(self.history)
        self.draft = ""
        self.width = 80
        self.complete = complete
        self.hint = ""                                           # a one-line message for the footer (completion choices, "press Ctrl+C again")
        self.interrupts = 0
        self.stop_word = "exit"                  # what a second Ctrl+C does, shown in the hint ("stop the agent" while one works)

    # ---------------------------------------------------------------- editing primitives
    def insert(self, s: str) -> None:
        self.text = self.text[:self.cur] + s + self.text[self.cur:]
        self.cur += len(s)

    def _line_start(self) -> int:
        return self.text.rfind("\n", 0, self.cur) + 1

    def _line_end(self) -> int:
        e = self.text.find("\n", self.cur)
        return len(self.text) if e < 0 else e

    def _word_left(self) -> int:
        i = self.cur
        while i > 0 and not WORD.match(self.text[i - 1]):
            i -= 1
        while i > 0 and WORD.match(self.text[i - 1]):
            i -= 1
        return i

    def _word_right(self) -> int:
        i = self.cur
        while i < len(self.text) and not WORD.match(self.text[i]):
            i += 1
        while i < len(self.text) and WORD.match(self.text[i]):
            i += 1
        return i

    def _vertical(self, delta: int) -> bool:
        """Move the cursor one visual row up/down, keeping the column. False when there is no row to go to."""
        rows = wrap(self.text, self.width)
        r, col = locate(self.text, self.cur, rows)
        if not 0 <= r + delta < len(rows):
            return False
        s, e = rows[r + delta]
        want, w, j = col - INDENT, 0, s
        while j < e and w + cell_width(self.text[j]) <= want:
            w += cell_width(self.text[j])
            j += 1
        self.cur = j
        return True

    def _history(self, step: int) -> None:
        if not self.history:
            return
        if self.hist_i == len(self.history):
            self.draft = self.text
        self.hist_i = max(0, min(len(self.history), self.hist_i + step))
        self.text = self.draft if self.hist_i == len(self.history) else self.history[self.hist_i]
        self.cur = len(self.text)

    def _complete(self) -> None:
        if self.complete is None:
            return
        start = max(self.text.rfind(" ", 0, self.cur), self.text.rfind("\n", 0, self.cur)) + 1
        word = self.text[start:self.cur]
        options: List[str] = []
        i = 0
        while len(options) < 40:
            o = self.complete(word, i, self.text)
            if o is None:
                break
            options.append(o)
            i += 1
        if not options:
            return
        prefix = options[0]
        for o in options[1:]:
            while not o.startswith(prefix):
                prefix = prefix[:-1]
        if len(prefix) > len(word):
            self.text = self.text[:start] + prefix + self.text[self.cur:]
            self.cur = start + len(prefix)
        if len(options) > 1:
            self.hint = "  ".join(o.rsplit("/", 1)[-1] or o for o in options[:12]) + (" …" if len(options) > 12 else "")

    # ---------------------------------------------------------------- one event
    def apply(self, ev: Event) -> Optional[str]:
        kind, val = ev
        if kind != "key" or val != "tab":
            self.hint = self.hint if val in ("ctrl-c",) else ""
        if kind == "char":
            self.interrupts = 0
            self.insert(val)
            return None
        if kind == "paste":
            self.interrupts = 0
            self.insert(re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", val).replace("\t", "    "))      # no terminal control codes from a paste
            return None
        k = val
        if k != "ctrl-c":
            self.interrupts = 0
        if k == "enter":
            if self.cur > 0 and self.text[self.cur - 1] == "\\":                     # `\` + Enter: a new line instead of sending
                self.text = self.text[:self.cur - 1] + "\n" + self.text[self.cur:]
                return None
            return "submit"
        if k == "newline":
            self.insert("\n")
        elif k == "backspace":
            if self.cur > 0:
                self.text, self.cur = self.text[:self.cur - 1] + self.text[self.cur:], self.cur - 1
        elif k == "delete":
            self.text = self.text[:self.cur] + self.text[self.cur + 1:]
        elif k == "left":
            self.cur = max(0, self.cur - 1)
        elif k == "right":
            self.cur = min(len(self.text), self.cur + 1)
        elif k == "home":
            self.cur = self._line_start()
        elif k == "end":
            self.cur = self._line_end()
        elif k == "word-left":
            self.cur = self._word_left()
        elif k == "word-right":
            self.cur = self._word_right()
        elif k == "up":
            if not self._vertical(-1):
                self._history(-1)
        elif k == "down":
            if not self._vertical(1):
                self._history(1)
        elif k == "up-hist":
            self._history(-1)
        elif k == "down-hist":
            self._history(1)
        elif k == "kill-eol":
            e = self._line_end()
            self.text = self.text[:self.cur] + (self.text[e + 1:] if e == self.cur and e < len(self.text) else self.text[e:])
        elif k == "ctrl-u":
            return "usage"
        elif k == "kill-word":
            s = self._word_left()
            self.text, self.cur = self.text[:s] + self.text[self.cur:], s
        elif k == "delete-word":
            e = self._word_right()
            self.text = self.text[:self.cur] + self.text[e:]
        elif k == "tab":
            self._complete()
        elif k == "ctrl-d":
            if not self.text:
                return "eof"
            self.text = self.text[:self.cur] + self.text[self.cur + 1:]
        elif k == "ctrl-c":
            if self.text:
                self.text, self.cur, self.interrupts = "", 0, 0
                return None
            self.interrupts += 1
            if self.interrupts >= 2:
                return "interrupt"
            self.hint = f"press Ctrl+C again to {self.stop_word}"
        elif k in ("shift-tab", "alt-m"):
            return "cycle"
        elif k == "ctrl-o":
            return "expand"
        return None

    def submitted(self) -> str:
        t = self.text
        if t.strip() and (not self.history or self.history[-1] != t):
            self.history.append(t)
        return t
