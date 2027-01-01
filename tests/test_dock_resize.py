"""Resizing the window while a task runs must not erase what is already on the screen. Needs tmux: it re-wraps and moves lines like a real terminal
(the emulator of test_dock does neither)."""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
ROOT = Path(__file__).resolve().parent.parent

CHILD = r"""
import faulthandler, sys, time
stacks = open({stacks!r}, "w")
faulthandler.dump_traceback_later(30, file=stacks)      # a turn that hangs (seen only in CI) leaves every thread's stack
sys.path.insert(0, {root!r})
from pathlib import Path
from tests.fakes import ScriptedLLM, call, say
from atun.ui.repl import repl
def step(n):
    def reply(messages):
        time.sleep(0.6)
        return call("run_shell", command=f"sleep 0.4; echo result-{{n}}")
    return reply
repl(root=Path({proj!r}), mode="auto", start_model=False, confirm_dir=True, llm=ScriptedLLM([step(n) for n in range(1, 11)] + [say("ALL DONE")]))
"""


# Known, intermittent, "taller" only: the terminal moves the text a moment before it tells the program the new size; a box redraw in that gap
# (the footer ticks 4x a second while a task runs) lands on lines that moved there. Only absolute drawing can do this; a fix means drawing the box
# relative to the cursor. The steps stay in the session (/out, Ctrl+O).
RACE = pytest.mark.xfail(reason="redraw between the terminal's reflow and SIGWINCH can cover earlier lines", strict=False)


@pytest.mark.parametrize("size", [pytest.param((100, 45), marks=RACE, id="taller"), pytest.param((100, 22), id="shorter"),
                                  pytest.param((60, 30), id="narrower"), pytest.param((150, 30), id="wider")])
def test_every_step_is_still_there_after_a_resize(tmp_path, size):
    (tmp_path / "proj").mkdir()
    script = tmp_path / "child.py"
    stacks = tmp_path / "stacks.txt"
    script.write_text(CHILD.format(root=str(ROOT), proj=str(tmp_path / "proj"), stacks=str(stacks)))
    env = {"ATUN_UI": "dock", "ATUN_PROVIDER": "ollama", "ATUN_CONFIG_DIR": str(tmp_path / "cfg"), "ATUN_STATE_DIR": str(tmp_path / "state"),
           "ATUN_HOME": str(tmp_path / "home"), "ATUN_MANAGED_DIR": str(tmp_path / "managed"), "ATUN_FUN": "false", "TERM": "xterm-256color"}
    socket = f"atun-test-{os.getpid()}-{size[0]}x{size[1]}"

    def tmux(*args):
        return subprocess.run(["tmux", "-L", socket, "-f", "/dev/null", *args], capture_output=True, text=True, timeout=10).stdout

    def screen():
        return tmux("capture-pane", "-p", "-J", "-S", "-2000")

    def diagnostics():
        audit = "".join(f.read_text()[-3000:] for f in sorted(tmp_path.rglob("audit-*.jsonl")))
        return f"\n--- child stacks ---\n{stacks.read_text() if stacks.exists() else '(none)'}\n--- audit log ---\n{audit or '(none)'}"

    def wait_for(text, timeout=40):
        end = time.time() + timeout
        while time.time() < end and text not in screen():
            time.sleep(0.2)
        assert text in screen(), screen() + diagnostics()
    def wait_for_the_box(timeout=40):
        """The banner is on screen before the input box reads keys, and what is typed in between is thrown away (tty.setcbreak flushes it)."""
        import termios
        with open(tmux("display-message", "-p", "#{pane_tty}").strip(), "rb", buffering=0) as tty:
            end = time.time() + timeout
            while time.time() < end and termios.tcgetattr(tty)[3] & termios.ICANON:
                time.sleep(0.05)
            assert not termios.tcgetattr(tty)[3] & termios.ICANON, screen() + diagnostics()
    command = "env -u COLUMNS -u LINES " + " ".join(f"{k}={v}" for k, v in env.items()) + f" {sys.executable} {script}; sleep 60"
    try:
        tmux("new-session", "-d", "-x", "100", "-y", "30", command)
        wait_for("Use this directory?")
        tmux("send-keys", "Enter")
        wait_for("/help")
        wait_for_the_box()
        tmux("send-keys", "-l", "go")
        tmux("send-keys", "Enter")
        wait_for("[4] $")
        tmux("resize-window", "-x", str(size[0]), "-y", str(size[1]))
        wait_for("ALL DONE")
        text = screen()
        assert [n for n in range(1, 11) if f"[{n}] $" not in text] == [], text
    finally:
        tmux("kill-server")
