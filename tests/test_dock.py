"""The docked layout, driven through a real pseudo-terminal and rendered by a terminal emulator (pyte): what the user would SEE."""
import copy
import fcntl
import os
import pty
import select
import struct
import sys
import termios
import time
from pathlib import Path

import pytest

pyte = pytest.importorskip("pyte")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a pty")

ROOT = Path(__file__).resolve().parent.parent
H, W = 28, 150

CHILD = r"""
import sys
sys.path.insert(0, {root!r})
from pathlib import Path
from tests.fakes import ScriptedLLM, call, say
from atun.ui.repl import repl
long = "\n\n".join(f"line {{i}} of a long answer" for i in range(1, 61))
repl(root=Path({proj!r}), mode={mode!r}, llm=ScriptedLLM([call("read_file", path="a.py"), say("Hello from the model."), say(long), call("run_shell", command="for i in 1 2 3; do echo install-step-$i; sleep 1; done"), say("slow done")]), start_model=False, confirm_dir=True)
"""


class Screen(pyte.Screen):
    """pyte has no alternate screen (a full-screen view gives the old screen back when it closes, as every real terminal does): added here."""
    ALT = 1049

    def set_mode(self, *modes, **kw):
        if kw.get("private") and self.ALT in modes:
            self._main = (copy.deepcopy(dict(self.buffer)), copy.copy(self.cursor))
            self.erase_in_display(2)
            return
        super().set_mode(*modes, **kw)

    def reset_mode(self, *modes, **kw):
        if kw.get("private") and self.ALT in modes:
            saved, self.cursor = self._main
            self.buffer.clear()
            self.buffer.update(saved)
            self.dirty.update(range(self.lines))
            return
        super().reset_mode(*modes, **kw)


class Term:
    def __init__(self, tmp_path, ui="dock", mode="manual", live="0", child=None):
        proj = tmp_path / "proj"
        proj.mkdir()
        (proj / "a.py").write_text("value_a = 1\n")
        env = {**os.environ, "TERM": "xterm-256color", "ATUN_UI": ui, "ATUN_CONFIG_DIR": str(tmp_path / "cfg"), "ATUN_STATE_DIR": str(tmp_path / "state"),
               "ATUN_HOME": str(tmp_path / "home"), "ATUN_MANAGED_DIR": str(tmp_path / "managed"), "ATUN_WORKSPACE": str(tmp_path / "ws"),
               "ATUN_PROVIDER": "ollama", "ATUN_LIVE_INPUT": live, "ATUN_MODEL": "qwen3:8b", "ATUN_FUN": "false", "PYTHONPATH": str(ROOT)}
        self.screen = Screen(W, H)
        self.stream = pyte.ByteStream(self.screen)
        pid, self.fd = pty.fork()
        if pid == 0:
            os.execvpe(sys.executable, [sys.executable, "-c", (child or CHILD).format(root=str(ROOT), proj=str(proj), mode=mode)], env)
        self.pid = pid
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", H, W, 0, 0))
        self.screen.write_process_input = lambda data: os.write(self.fd, data.encode())      # answers the cursor-position query like a real terminal
        self.exited = False

    def pump(self, seconds=0.3):
        end = time.time() + seconds
        while time.time() < end:
            ready, _, _ = select.select([self.fd], [], [], 0.05)
            if ready:
                try:
                    data = os.read(self.fd, 65536)
                except OSError:
                    self.exited = True
                    return
                if not data:
                    self.exited = True
                    return
                self.stream.feed(data)

    def settle(self, quiet=0.45, timeout=10):
        """Wait until the screen has stopped changing for `quiet` seconds (a fixed sleep is too short on a loaded machine)."""
        end, last, since = time.time() + timeout, None, time.time()
        while time.time() < end:
            self.pump(0.1)
            now = (self.text(), self.screen.cursor.y, self.screen.cursor.x)
            if now != last:
                last, since = now, time.time()
            elif time.time() - since >= quiet:
                return
            if self.exited:
                return

    def lines(self):
        return [ln.rstrip() for ln in self.screen.display]

    def text(self):
        return "\n".join(self.lines())

    def wait_for(self, needle, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            self.pump(0.2)
            if needle in self.text():
                return True
            if self.exited:
                break
        return needle in self.text()

    def send(self, s):
        os.write(self.fd, s.encode())

    def close(self):
        try:
            os.kill(self.pid, 9)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except OSError:
            pass
        os.close(self.fd)


@pytest.fixture
def term(tmp_path):
    t = Term(tmp_path)
    yield t
    t.close()


def ready(t, timeout=20):
    """The box is ready for typing when the prompt is IN it (the editor is running and the terminal is in raw mode): the footer alone appears
    a moment earlier, and a key typed in between is handled by the terminal's own line discipline (Ctrl+C would be a signal)."""
    end = time.time() + timeout
    while time.time() < end:
        t.pump(0.1)
        if t.lines()[H - 3].startswith("❯") and t.screen.cursor.y == H - 3:
            return True
    return False


def start(t):
    assert t.wait_for("Use this directory?")
    t.send("\r")
    assert t.wait_for("/help · Shift+Tab mode")
    assert ready(t)


def test_the_input_box_is_fixed_to_the_bottom_with_a_footer(term):
    start(term)
    L = term.lines()
    assert set(L[H - 4]) == {"─"} and L[H - 4] == L[H - 2] == "─" * W                  # top and bottom rule of the box
    assert L[H - 3].startswith("❯")                                                    # the prompt sits in the box
    assert "manual" in L[H - 1] and "/help · Shift+Tab mode" in L[H - 1]                                # footer: mode, model, folder, key hints
    assert "atun" in "\n".join(L[:H - 4]) and "Good" in "\n".join(L[:H - 4])             # the welcome is above, in the scrolling area
    assert term.screen.cursor.y == H - 3                                                 # the cursor is in the box


def test_a_turn_scrolls_above_the_box_which_stays_put(term):
    start(term)
    term.send("hello\r")
    assert term.wait_for("Hello from the model.")
    term.settle()
    L = term.lines()
    assert L[H - 4] == L[H - 2] == "─" * W and L[H - 3].startswith("❯") and "manual" in L[H - 1]      # the box is back, empty and ready
    above = "\n".join(L[:H - 4])
    assert "❯ hello" in above and "Hello from the model." in above                                    # the message and the answer are in the conversation
    assert term.screen.cursor.y == H - 3


def test_long_output_scrolls_inside_the_region_and_never_touches_the_box(term):
    start(term)
    term.send("one\r")
    assert term.wait_for("Hello from the model.")
    term.settle()
    term.send("two\r")
    assert term.wait_for("line 60 of a long answer")
    term.settle()
    L = term.lines()
    assert L[H - 4] == L[H - 2] == "─" * W and "manual" in L[H - 1]
    assert "line 60 of a long answer" in "\n".join(L[H - 12:H - 4])                                  # the end of the answer sits just above the box
    assert "line 1 of a long answer" not in term.text()                                              # the start scrolled away


def test_exit_gives_the_terminal_back(term):
    start(term)
    term.send("hello\r")
    assert term.wait_for("Hello from the model.")
    term.settle()
    term.send("/exit\r")
    end = time.time() + 5
    while time.time() < end and not term.exited:
        term.pump(0.2)
    assert term.exited                                                                                # the program ended
    L = term.lines()
    assert not any(set(ln) == {"─"} and len(ln) == W for ln in L)                                     # the box is gone
    assert "Shift+Tab mode" not in term.text()
    term.stream.feed(b"\r\n$ typed after exit\r\n" * 40)                                              # a shell would now print: the screen must scroll normally again
    assert "typed after exit" in term.lines()[H - 2] or "typed after exit" in term.lines()[H - 3]      # (a leftover scroll region would pin rows)


def test_classic_mode_is_the_old_inline_prompt(tmp_path):
    t = Term(tmp_path, ui="classic")
    try:
        start_classic = t.wait_for("Use this directory?")
        assert start_classic
        t.send("\r")
        assert t.wait_for("atun[manual]>")
        assert not any(set(ln) == {"─"} and len(ln) == W for ln in t.lines())
    finally:
        t.close()


def test_the_mode_key_changes_the_footer_and_keeps_what_was_typed(term):
    start(term)
    term.send("half a mess")
    term.settle()
    term.send("\x1b[Z")                                                                               # Shift+Tab
    assert term.wait_for("mode: auto-edit")
    term.settle()
    L = term.lines()
    assert L[H - 4] == L[H - 2] == "─" * W and "auto-edit" in L[H - 1] and "manual" not in L[H - 1]      # the footer shows the new mode
    assert "half a mess" in L[H - 3]                                                                  # the typed text is back in the box
    assert "mode: auto-edit" in "\n".join(L[:H - 4]) and "half a mess" not in "\n".join(L[:H - 4])      # nothing leaked into the conversation


def test_ctrl_d_leaves_cleanly_too(term):
    start(term)
    term.send("\x04")
    end = time.time() + 5
    while time.time() < end and not term.exited:
        term.pump(0.2)
    assert term.exited and not any(set(ln) == {"─"} and len(ln) == W for ln in term.lines())


def test_resizing_the_window_moves_the_box_to_the_new_bottom(term):
    start(term)
    nh, nw = 36, 120
    fcntl.ioctl(term.fd, termios.TIOCSWINSZ, struct.pack("HHHH", nh, nw, 0, 0))                         # sends SIGWINCH to the program
    term.screen.resize(nh, nw)
    term.settle()
    term.send("hello\r")
    assert term.wait_for("Hello from the model.")
    term.settle()
    L = term.lines()
    assert L[nh - 4] == L[nh - 2] == "─" * nw and L[nh - 3].startswith("❯") and "manual" in L[nh - 1]    # at the NEW bottom
    middle = L[: nh - 4]
    assert not any(set(ln) == {"─"} for ln in middle if ln)                                           # no leftover box from the old size


def test_held_back_messages_appear_after_the_message_is_sent():
    import io

    from atun.ui.status import StatusLine
    out = io.StringIO()
    s = StatusLine(out=out, enabled=False)
    s.defer = True
    s.write("model prompt warmed up")
    assert out.getvalue() == ""                                                                       # not while the cursor is in the box
    s.flush()
    assert "model prompt warmed up" in out.getvalue() and s.defer is False


def test_ctrl_o_expands_the_steps_above_the_box_and_keeps_the_typed_text(term):
    start(term)
    term.send("hello\r")
    assert term.wait_for("Hello from the model.")
    term.settle()
    assert "value_a = 1" not in term.text()                                                          # collapsed: the file's content is not shown
    term.send("half a line")
    term.settle()
    term.send("\x0f")                                                                                # Ctrl+O
    assert term.wait_for("value_a = 1")
    term.settle()
    L = term.lines()
    assert L[H - 4] == L[H - 2] == "─" * W and "manual" in L[H - 1]                                   # the box is intact
    assert "half a line" in L[H - 3] and "value_a = 1" in "\n".join(L[: H - 4])                       # the typed text is back; the step output is in the conversation
    assert "half a line" not in "\n".join(L[: H - 4])


# ------------------------------------------------------------------ the box grows with the message
def box(t):
    """(top row index, number of text rows) of the box as drawn: the two full-width rules around the text rows, then the footer."""
    L = t.lines()
    rules = [i for i, ln in enumerate(L) if ln and set(ln) == {"─"} and len(ln) == W]
    return (rules[-2], rules[-1] - rules[-2] - 1) if len(rules) >= 2 else (None, 0)


def test_a_long_message_wraps_and_the_box_grows_upward_then_sending_shrinks_it(term):
    start(term)
    assert box(term) == (H - 4, 1)
    top_before = [ln for ln in term.lines()[: H - 4] if ln.strip()][-1]                   # the last conversation line above the box
    term.send("word " * 60)                                                                # 300 characters: more than two rows at 150 columns
    term.settle()
    top, rows = box(term)
    assert rows == 3 and top == H - 6                                                      # the box is three rows tall and still ends at the bottom
    L = term.lines()
    assert L[H - 1].strip().startswith("manual") and L[H - 2] == "─" * W                   # footer and bottom rule did not move
    assert L[top + 1].startswith("❯ word word") and L[top + 2].startswith("  word") and L[top + 3].startswith("  word")
    assert top_before in term.text()                                                       # the conversation was pushed up, not overwritten
    assert term.screen.cursor.y == top + 3                                                 # the cursor is on the last text row
    term.send("\r")
    assert term.wait_for("Hello from the model.")
    term.settle()
    assert box(term) == (H - 4, 1)                                                         # back to one row
    assert "❯ word word" in "\n".join(term.lines()[: H - 4])                                  # the whole message went into the conversation


def test_alt_enter_and_a_pasted_block_make_a_multi_line_message(term):
    start(term)
    term.send("line one")
    term.send("\x1b\r")                                                                    # Alt+Enter
    term.send("line two")
    term.settle()
    assert box(term)[1] == 2
    term.send("\x1b\r")
    term.send("\x1b[200~third\nfourth\x1b[201~")                                           # a bracketed paste with a newline in it
    term.settle()
    top, rows = box(term)
    L = term.lines()
    assert rows == 4 and L[top + 1].startswith("❯ line one") and L[top + 2].startswith("  line two") and L[top + 3].startswith("  third") and L[top + 4].startswith("  fourth")
    term.send("\r")
    assert term.wait_for("Hello from the model.")
    term.settle()
    above = "\n".join(term.lines()[: H - 4])
    assert "❯ line one" in above and "line two" in above and "(pasted 4 lines)" in above
    assert box(term) == (H - 4, 1)


def test_the_box_stops_growing_at_ten_rows_and_keeps_the_cursor_visible(term):
    start(term)
    for i in range(14):
        term.send(f"row {i}")
        term.send("\x1b\r")
    term.send("the last row")
    term.settle()
    top, rows = box(term)
    assert rows == 10 and top == H - 13
    L = term.lines()
    assert "the last row" in L[top + rows] and L[H - 1].strip().startswith("manual")        # the row being typed is in view
    assert term.screen.cursor.y == top + rows
    assert "row 0" not in "\n".join(L[top + 1: top + 1 + rows])                              # the oldest rows scrolled out of the box, not out of the editor
    term.send("\x03")                                                                       # Ctrl+C: clear the text
    term.pump(0.2)


def test_deleting_text_shrinks_the_box_and_leaves_no_ghost_rows(term):
    start(term)
    term.send("a " * 200)                                                                  # grows to three rows
    term.settle()
    assert box(term)[1] >= 2
    term.send("\x7f" * 400)                                                                # backspace everything
    term.settle()
    assert box(term) == (H - 4, 1)
    L = term.lines()
    rules = [i for i, ln in enumerate(L) if ln and set(ln) == {"─"} and len(ln) == W]
    assert rules == [H - 4, H - 2]                                                         # exactly one box: no rule left behind from the taller one
    assert L[H - 3].strip() == "❯"


def test_up_arrow_brings_back_the_previous_message(term):
    start(term)
    term.send("hello\r")
    assert term.wait_for("Hello from the model.")
    term.settle()
    term.send("\x1b[A")                                                                    # up
    term.settle()
    assert term.lines()[H - 3].startswith("❯ hello")


def test_wide_characters_and_emoji_do_not_break_the_layout(term):
    start(term)
    term.send("日本語 🙂 " * 30)
    term.settle()
    top, rows = box(term)
    assert rows >= 2
    L = term.lines()
    assert L[H - 1].strip().startswith("manual") and L[H - 2] == "─" * W and "日本語" in L[top + 1]


def test_ctrl_c_clears_the_box_and_a_second_one_on_an_empty_box_leaves(term):
    start(term)
    term.send("something typed")
    term.settle()
    term.send("\x03")
    term.settle()
    assert term.lines()[H - 3].strip() == "❯" and not term.exited                              # first Ctrl+C: only clears
    term.send("\x03")
    term.settle()
    assert "press Ctrl+C again to exit" in term.text() and not term.exited
    term.send("\x03")
    end = time.time() + 5
    while time.time() < end and not term.exited:
        term.pump(0.2)
    assert term.exited


def test_resizing_while_the_box_is_tall_re_anchors_it(term):
    start(term)
    term.send("word " * 60)
    term.settle()
    nh, nw = 36, 120
    fcntl.ioctl(term.fd, termios.TIOCSWINSZ, struct.pack("HHHH", nh, nw, 0, 0))
    term.screen.resize(nh, nw)
    term.settle()
    L = term.lines()
    rules = [i for i, ln in enumerate(L) if ln and set(ln) == {"─"} and len(ln) == nw]
    assert len(rules) == 2 and rules[1] == nh - 2 and rules[1] - rules[0] - 1 >= 3        # one box, ending at the NEW bottom, still tall enough for the text
    assert L[nh - 1].strip().startswith("manual")


def test_a_slow_command_shows_its_latest_output_next_to_the_spinner_and_stays_expandable(tmp_path):
    t = Term(tmp_path, mode="auto")
    try:
        assert t.wait_for("Use this directory?")
        t.send("\r")
        assert t.wait_for("Ctrl+D") and ready(t)
        t.send("one\r")
        assert t.wait_for("Hello from the model.")
        t.settle()
        t.send("two\r")
        assert t.wait_for("line 60 of a long answer")
        t.settle()
        t.send("run the install\r")
        assert t.wait_for("install-step-1", timeout=10)                                                # the command's output appears while it is still running
        L = t.lines()
        status_rows = [ln for ln in L[: H - 4] if "install-step-" in ln and "Running" in ln]
        assert status_rows, "the spinner line should carry the latest output line"
        assert L[H - 4] == "─" * W and L[H - 2] == "─" * W                                              # the box stays put meanwhile
        assert t.wait_for("slow done", timeout=15)
        t.settle()
        t.send("\x0f")                                                                                  # Ctrl+O: the full output of the step
        assert t.wait_for("install-step-3")
        above = "\n".join(t.lines()[: H - 4])
        assert "install-step-1" in above and "install-step-2" in above and "install-step-3" in above
    finally:
        t.close()


def test_ctrl_u_opens_the_usage_screen_and_closes_it_keeping_what_was_typed(term):
    start(term)
    term.send("half a sentence")
    term.send("\x15")
    term.settle()
    assert "DeepSeek usage" in term.text() and "Ctrl+U back" in term.text() and "half a sentence" not in term.text()
    term.send("\x15")
    term.settle()
    assert "DeepSeek usage" not in term.text() and "half a sentence" in term.text()
    term.send(" goes on")
    term.settle()
    assert "half a sentence goes on" in term.text()


SLOW = r"""
import sys, time
sys.path.insert(0, {root!r})
from pathlib import Path
from tests.fakes import ScriptedLLM, call, say
from atun.ui.repl import repl
steps = [call("run_shell", command=f"sleep 1; echo result-of-step-{{n}}") for n in range(1, 4)]
repl(root=Path({proj!r}), mode={mode!r}, llm=ScriptedLLM(steps + [say("ALL DONE, the final report.")]), start_model=False, confirm_dir=True)
"""


@pytest.mark.parametrize("resize", [False, True])
def test_output_after_the_usage_screen_is_still_shown(tmp_path, resize):
    term = Term(tmp_path, mode="auto", live="1", child=SLOW)
    try:
        start(term)
        term.send("run the steps\r")
        assert term.wait_for("[1]")
        term.send("\x15")
        assert term.wait_for("Ctrl+U back")
        if resize:
            fcntl.ioctl(term.fd, termios.TIOCSWINSZ, struct.pack("HHHH", H + 8, W, 0, 0))
            term.screen.resize(H + 8, W)
        term.pump(4.5)                                  # the task goes on and ends while the screen is open
        term.send("\x15")
        assert term.wait_for("ALL DONE, the final report."), term.text()
        assert "[3]" in term.text() and "Finished" in term.text()
    finally:
        term.close()


ASKS = r"""
import sys, time
sys.path.insert(0, {root!r})
from pathlib import Path
from tests.fakes import ScriptedLLM, call, say
from atun.ui.repl import repl
def ask(messages):
    time.sleep(3)
    return call("run_shell", command="touch made-it")
repl(root=Path({proj!r}), mode={mode!r}, llm=ScriptedLLM([ask, say("ALL DONE, the final report.")]), start_model=False, confirm_dir=True)
"""


@pytest.mark.parametrize("when", ["at the question", "before the question"])
def test_the_usage_key_never_answers_a_question(tmp_path, when):
    term = Term(tmp_path, mode="manual", live="1", child=ASKS)
    try:
        start(term)
        term.send("make the file\r")
        if when == "at the question":
            assert term.wait_for("allow?")
        else:
            assert term.wait_for("working")                          # the question arrives while the usage screen is open
        term.send("\x15")
        assert term.wait_for("Ctrl+U back"), term.text()
        if when == "before the question":
            assert term.wait_for("● working")                        # the task's progress stays visible there
        term.pump(3.5)
        term.send("\x15")
        assert term.wait_for("allow?"), term.text()
        term.settle()
        assert not (tmp_path / "proj" / "made-it").exists()
        term.send("y\r")
        assert term.wait_for("ALL DONE, the final report."), term.text()
        assert (tmp_path / "proj" / "made-it").exists()
    finally:
        term.close()
