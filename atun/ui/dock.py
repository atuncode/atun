"""The docked layout (like Claude Code): the output scrolls in the upper part of the terminal, and the input stays at the bottom in a box
with a status footer under it.

    ... conversation scrolls here (a terminal scroll region: rows 1..H-4, so the terminal's own scrollback still works) ...
    ────────────────────────────────────────────────────────────
    ❯ the message you are typing; when it is longer than a row (or has
      several lines) the box grows upward, up to about ten rows
    ────────────────────────────────────────────────────────────
      manual · gemini · ~/project            /help · Shift+Tab mode · Alt+Enter newline · Ctrl+D exit

It only turns on for a real terminal (stdin and stdout are TTYs, not TERM=dumb, not Windows, at least 14 rows) and ATUN_UI is not `classic`; in every
other case the REPL stays the plain inline prompt it always was. The terminal is always put back (atexit + a `finally` in the REPL): a scroll
region left behind would wreck the user's shell."""
import atexit
import os
import re
import select
import shutil
import signal
import sys
import time
from typing import Any, Callable, List, Optional, Tuple

ROWS = 4                       # rule, input, rule, footer (with one input row: the box grows with the message)
MIN_HEIGHT = 14


def wanted(out=None, inp=None) -> bool:
    out, inp = out or sys.stdout, inp or sys.stdin
    try:
        tty = out.isatty() and inp.isatty()
    except (AttributeError, ValueError):
        return False
    if not tty or os.getenv("ATUN_UI", "dock").lower() == "classic" or os.getenv("TERM", "") in ("dumb", "") or sys.platform == "win32":
        return False
    return shutil.get_terminal_size((80, 24)).lines >= MIN_HEIGHT


def cursor_pos(out=None, timeout: float = 0.4) -> Optional[Tuple[int, int]]:
    """(row, col), 1-based, asked from the terminal itself (ESC [ 6 n). None when it does not answer."""
    out = out or sys.stdout
    try:
        import termios
        import tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
    except Exception:
        return None
    try:
        tty.setcbreak(fd)
        out.write("\x1b[6n")
        out.flush()
        buf, end = "", time.time() + timeout
        while time.time() < end and "R" not in buf:
            ready, _, _ = select.select([fd], [], [], max(end - time.time(), 0))
            if ready:
                buf += os.read(fd, 64).decode("utf-8", "ignore")
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    m = re.search(r"\x1b\[(\d+);(\d+)R", buf)
    return (int(m.group(1)), int(m.group(2))) if m else None


class Dock:
    def __init__(self, left: Callable[[], str], right: str = "", out=None, rule: Callable[[str], str] = lambda s: s,
                 enabled: Optional[bool] = None, editor: Optional[bool] = None):
        self.out = out or sys.stdout
        self.left, self.right, self.rule = left, right, rule
        self.enabled = wanted(self.out) if enabled is None else enabled
        self.editor_on = editor if editor is not None else _raw_mode_available()
        self.active = False
        self.h = self.w = 0
        self.rows = 1                              # text rows in the box: grows with the message
        self.max_rows = 10
        self.history: List[str] = []
        self._resume: Tuple[int, int] = (1, 1)     # where the conversation ends (where output continues)
        self._winch = False
        self._typing = False                       # the cursor is in the box (the user is typing a message)
        self._editing = False                      # ... with our own line editor (not readline)
        self._prompt = ""
        self._old_winch: Any = None
        self.fast_tick = False                     # True while a task runs: the footer is redrawn 4x a second so its indicator animates
        self.stop_word = "exit"                   # what a second Ctrl+C does (the REPL sets "stop the agent" while a task runs)
        self._carry = (0, 0.0)                     # Ctrl+C presses made before the prompt woke up for background news: the count survives the wake-up

    @property
    def dock_h(self) -> int:
        return self.rows + 3                       # top rule + text rows + bottom rule + footer

    # ------------------------------------------------------------------ lifecycle
    def begin(self) -> bool:
        """Fix the input box to the bottom. Call once the welcome and the start-up messages are printed."""
        if not self.enabled:
            return False
        pos = cursor_pos(self.out)
        if pos is None:                                           # a loaded machine can be slower than the first try's timeout: one retry
            pos = cursor_pos(self.out, timeout=1.0)
        if pos is None:                                           # still nothing: the terminal does not answer, stay classic rather than guess
            self.enabled = False
            return False
        self._size()
        row, bottom = pos[0], self.h - self.dock_h
        over = row - bottom
        if over > 0:                                              # the content already reaches the dock rows: scroll it up so none is lost
            self._w(f"\x1b[{self.h};1H" + "\n" * over)
            row -= over
        self._w(f"\x1b[1;{bottom}r\x1b[{max(row, 1)};1H")          # (setting the region homes the cursor, so put it back under the content)
        self.active = True
        self._paint(typing=False)
        self._w(f"\x1b[{max(row, 1)};1H")
        atexit.register(self.end)
        try:
            self._old_winch = signal.signal(signal.SIGWINCH, self._on_winch)
        except (ValueError, AttributeError, OSError):             # not the main thread / no SIGWINCH here
            self._old_winch = None
        return True

    def end(self) -> None:
        """Give the terminal back: remove the box, reset the scroll region. Safe to call twice."""
        if not self.active:
            return
        self.active = False
        top = self.h - self.dock_h + 1
        self._w(f"\x1b[?2004l\x1b[?25h\x1b[{top};1H\x1b[J\x1b[r")   # paste mode off, cursor on, clear the box rows, the whole screen scrolls again
        self._w(f"\x1b[{max(top - 1, 1)};1H")
        if self._old_winch is not None:
            try:
                signal.signal(signal.SIGWINCH, self._old_winch)
            except (ValueError, OSError):
                pass

    # ------------------------------------------------------------------ one message
    def read(self, prompt: str, reader: Callable[[str], str], poll: Optional[Callable[[], bool]] = None) -> str:
        """Show the box with the cursor in it and take one message. With our own editor the box grows as the text gets longer; without raw-mode
        support `reader` (readline) is used and the text stays on one row. Afterwards the cursor goes back under the conversation."""
        if not self.active:
            return reader(prompt)
        if self.editor_on:
            return self._edit(prompt, poll)
        self._w("\x1b7")                                          # where the conversation ends
        if self._winch:
            self._resize()
            self._w("\x1b8\x1b7")                                 # (resizing homed the cursor: back to the same place, saved again)
        self._paint(typing=True)
        self._typing, self._prompt = True, prompt
        try:
            return reader(prompt)
        finally:
            self._typing = False
            self._paint(typing=False)                             # empty box again while the agent works
            self._w("\x1b8")

    def echo(self, text: str, marker: str = "❯") -> None:
        """The submitted message stays in the conversation, like the prompt did."""
        shown = text.splitlines() or [""]
        self._w("\n")
        more = f"  (+{len(shown) - 3} lines)" if len(shown) > 3 else ""
        self._w(f"{marker} {shown[0]}\n" + "".join(f"  {ln}\n" for ln in shown[1:3]) + (more + "\n" if more else ""))

    # ------------------------------------------------------------------ the line editor
    def _edit(self, prompt: str, poll: Optional[Callable[[], bool]] = None) -> str:
        import termios
        import tty

        from atun.ui import paste
        from atun.ui.lineedit import Editor, KeyParser
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        resized = self._winch                                     # changed while no box was being edited: the cursor is at the conversation's end
        pos = cursor_pos(self.out)                                # where the conversation ends: output continues there afterwards
        self._resume = pos if pos else (max(self.h - self.dock_h, 1), 1)
        if resized:
            self._relayout(self._resume if pos else None)
        ed = Editor(self.history, text=paste.PENDING.pop("text", ""), complete=paste.complete)
        paste.clear_prefill_hook()                                # the box has the text now: a leftover readline hook must not push it into some later question
        ed.stop_word = self.stop_word
        presses, at = self._carry
        self._carry = (0, 0.0)
        if presses and time.time() - at < 4:                      # "Ctrl+C twice" must still work when the box was rebuilt in between
            ed.interrupts = presses
            ed.hint = f"press Ctrl+C again to {self.stop_word}"
        parser = KeyParser()
        tty.setcbreak(fd)
        raw = termios.tcgetattr(fd)
        raw[3] &= ~(termios.ISIG | termios.IEXTEN)                # Ctrl+C / Ctrl+O arrive as keys, not as signals or terminal functions
        raw[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR | termios.IXON)     # Enter stays \r (Ctrl+J is a new line); Ctrl+S/Ctrl+Q do not freeze it
        termios.tcsetattr(fd, termios.TCSADRAIN, raw)
        self._w("\x1b[?2004h")                                    # bracketed paste: a pasted block arrives as one piece, newlines intact
        self._typing = self._editing = True
        self._prompt = prompt
        last_poll = last_tick = time.time()
        last_footer = self._footer()
        cursor_row = 0                                            # the cursor's text row inside the box, as last drawn
        try:
            cursor_row = self._draw(ed, prompt)
            while True:
                if self._winch:
                    self._relayout(self._end_after_resize(cursor_row))
                    cursor_row = self._draw(ed, prompt)
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready:
                    data = os.read(fd, 4096)
                    if not data:
                        raise EOFError
                    events = parser.feed(data)
                else:
                    events = parser.feed(b"", idle=True)
                    now = time.time()
                    if poll is not None and now - last_poll >= 0.5:        # something happened in the background (a job finished, a question for you)
                        last_poll = now
                        if poll():
                            self._carry = (ed.interrupts, time.time())
                            return "\x00" + ed.text                         # the REPL deals with it and comes back with your text in the box
                    if now - last_tick >= (0.25 if self.fast_tick else 1.0):       # the footer shows what the background work is doing
                        last_tick = now
                        foot = self._footer()
                        if foot != last_footer:
                            last_footer = foot
                            cursor_row = self._draw(ed, prompt)
                    if not events:
                        continue
                action = None
                for ev in events:
                    action = ed.apply(ev)
                    if action:
                        break
                if action == "submit":
                    return paste.clean_paste(ed.submitted())
                if action == "eof":
                    raise EOFError
                if action == "interrupt":
                    raise KeyboardInterrupt
                if action in ("cycle", "expand", "usage"):
                    return {"cycle": paste.CYCLE_KEY, "expand": paste.EXPAND_KEY, "usage": paste.USAGE_KEY}[action] + ed.text
                cursor_row = self._draw(ed, prompt)
        finally:
            if self._winch and self.active:                       # resized just as the box hands over to output: adjust first, or it is written
                self._relayout(self._end_after_resize(cursor_row))   # where the old size put it, over what is already there
            self._typing = self._editing = False
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            self._w("\x1b[?2004l")
            self._set_rows(1)
            self._paint(typing=False)                             # the empty box while the agent works
            self._w(f"\x1b[{self._resume[0]};{self._resume[1]}H")   # output continues under the conversation

    def _draw(self, ed: Any, prompt: str) -> int:
        from atun.ui.lineedit import locate, wrap
        ed.width = self.w
        rows = wrap(ed.text, self.w)
        r, col = locate(ed.text, ed.cur, rows)
        self._set_rows(max(1, min(self.max_rows, len(rows))))
        view = 0
        if len(rows) > self.rows:                                 # more text than the box can show: keep the cursor row in view
            view = min(max(r - self.rows + 1, 0), len(rows) - self.rows)
            if r < view:
                view = r
        lines = []
        for i in range(view, view + self.rows):
            if i < len(rows):
                s, e = rows[i]
                lines.append((prompt if i == 0 else "  ") + ed.text[s:e].replace("\n", " "))
            else:
                lines.append("")
        self._paint_box(lines, (r - view, col), ed.hint)
        return r - view

    def _set_rows(self, n: int) -> None:
        """Change the number of text rows. Growing takes rows from the bottom of the conversation area (scrolling the conversation up only
        when it reaches them); shrinking gives them back and wipes what the box left there."""
        if n == self.rows:
            return
        old_top = self.h - self.dock_h + 1
        new_bottom = self.h - (n + 3)
        if n > self.rows:
            need = self._resume[0] - new_bottom
            if need > 0:                                          # the conversation ends below the new edge: push it up
                self._w(f"\x1b[{self.h - self.dock_h};1H" + "\n" * need)
                self._resume = (max(self._resume[0] - need, 1), self._resume[1])
        self._w(f"\x1b[1;{new_bottom}r")
        if n < self.rows:
            self._w("".join(f"\x1b[{r};1H\x1b[2K" for r in range(old_top, self.h - (n + 3) + 2)))
        self.rows = n

    def _paint_box(self, lines: List[str], cursor: Optional[Tuple[int, int]], hint: str = "") -> None:
        top = self.h - self.dock_h + 1
        rule = self.rule("─" * self.w)
        out = [f"\x1b[?25l\x1b[{top};1H\x1b[2K{rule}"]
        for i in range(self.rows):
            out.append(f"\x1b[{top + 1 + i};1H\x1b[2K{lines[i] if i < len(lines) else ''}")
        foot = ("  " + hint)[: self.w - 1] if hint else self._footer()
        out.append(f"\x1b[{top + self.rows + 1};1H\x1b[2K{rule}\x1b[{self.h};1H\x1b[2K{self.rule(foot) if hint else foot}")
        if cursor is not None:
            out.append(f"\x1b[{top + 1 + cursor[0]};{cursor[1] + 1}H\x1b[?25h")
        self._w("".join(out))

    # ------------------------------------------------------------------ drawing
    def _size(self) -> None:
        size = shutil.get_terminal_size((80, 24))
        self.w, self.h = size.columns, size.lines
        self.max_rows = max(1, min(10, (self.h - 8) // 2))

    def _w(self, s: str) -> None:
        self.out.write(s)
        self.out.flush()

    def _footer(self) -> str:
        """Left: mode, model, folder (cut to fit). Right: the key hints, the longest variant that still fits."""
        left = "  " + self.left()
        plain = re.sub(r"\x1b\[[0-9;]*m", "", left)
        parts = self.right.split(" · ") if self.right else []
        hints = [" · ".join(parts[:n]) for n in range(len(parts), 0, -1)]
        for h in hints:
            room = self.w - len(plain) - len(h) - 2
            if h and room >= 2:
                return left + " " * room + h
        if len(plain) > self.w - 1:                                 # too long even alone: cut the plain text
            return plain[: self.w - 2] + "…"
        return left

    def _paint(self, typing: bool) -> None:
        """The one-row box (idle, or the readline fallback): rules, an empty input row, the footer."""
        top = self.h - self.dock_h + 1
        self._paint_box([], (0, 0) if typing else None)
        if typing:
            self._w(f"\x1b[{top + 1};1H")

    def reframe(self) -> None:
        """After a full-screen view: the region and the box again, with the cursor back where the conversation ends. Left on the footer,
        everything printed afterwards would be lost under the box."""
        if not self.active:
            return
        self._relayout(cursor_pos(self.out) or self._resume)      # asked before anything here moves the cursor
        self._paint(typing=False)
        self._w(f"\x1b[{self._resume[0]};{self._resume[1]}H\x1b[?25h")

    def _on_winch(self, *_args) -> None:
        """The window changed size. With our editor the loop notices the flag within a tenth of a second; with readline the box moves at
        once and the line is redrawn in it; while idle it is done at the next prompt."""
        if self._editing or not self._typing:
            self._winch = True
            return
        self._resize()
        self._w(f"\x1b[{self.h - 2};1H\x1b[2K{self._prompt}{self._buffer()}")

    @staticmethod
    def _buffer() -> str:
        rl = sys.modules.get("readline")
        try:
            return rl.get_line_buffer() if rl else ""
        except Exception:
            return ""

    def _end_after_resize(self, cursor_row: int) -> Optional[Tuple[int, int]]:
        """Where the conversation ends after the window changed under the box. The terminal moves and re-wraps the text, but the cursor stays
        with its line: it is in the box, a known distance below that end. None = the terminal does not answer."""
        pos = cursor_pos(self.out)
        if pos is None:
            return None
        width = shutil.get_terminal_size((self.w, self.h)).columns
        rule_rows = max(1, -(-self.w // max(width, 1)))           # the box's top rule wraps onto more rows in a narrower window
        gap = max(0, self.h - self.dock_h - self._resume[0])      # empty rows between the conversation and the box
        return (pos[0] - cursor_row - rule_rows - 1 - gap, self._resume[1])

    def _relayout(self, end: Optional[Tuple[int, int]] = None) -> None:
        """A new window size: wipe everything below the conversation (old box rows included), push the conversation up into the scrollback
        if the box now needs its rows, set the region. `end` = where the conversation ends on the new screen (the old row is kept without it)."""
        self._winch = False
        self._size()
        if self.h < MIN_HEIGHT:
            return
        self.rows = max(1, min(self.rows, self.max_rows))
        bottom = self.h - self.dock_h
        row, col = end or self._resume
        row = max(1, min(row, self.h))
        self._w(f"\x1b[r\x1b[{min(row + 1, self.h)};1H\x1b[J")
        if row > bottom:
            self._w(f"\x1b[{self.h};1H" + "\n" * (row - bottom))
            row = bottom
        self._w(f"\x1b[1;{bottom}r")
        self._resume = (row, col)

    def _resize(self) -> None:
        self._winch = False
        old = (self.h, self.w)
        self._size()
        if (self.h, self.w) == old or self.h < MIN_HEIGHT:
            return
        if self.h >= old[0]:                                       # the old box rows are now part of the conversation area: wipe them
            self._w(f"\x1b[{old[0] - self.dock_h + 1};1H" + "\x1b[2K\n" * (self.dock_h - 1) + "\x1b[2K")
        self._w(f"\x1b[1;{self.h - self.dock_h}r")                # new region (homes the cursor: the caller saves it right after)
        self._paint(typing=False)


def _raw_mode_available() -> bool:
    try:
        import termios  # noqa: F401
        import tty  # noqa: F401
        return True
    except ImportError:
        return False
