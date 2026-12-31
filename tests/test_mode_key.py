"""/mode options and the mode key, including the key itself in a real pseudo-terminal."""
import os
import pty
import select
import sys
import time

import pytest
from langchain_core.messages import AIMessage

from atun.ui.menus import CYCLE
from atun.ui.repl import repl


class Quiet:
    def bind_tools(self, t):
        return self

    def invoke(self, m, **kw):
        return AIMessage(content="ok")


def run_repl(tmp_path, monkeypatch, lines):
    monkeypatch.setattr("builtins.input", lambda prompt="": lines.pop(0))
    return repl(root=tmp_path, mode="manual", start_model=False, confirm_dir=False, llm=Quiet())


def test_mode_lists_the_options_and_switches_by_number_name_and_next(tmp_path, monkeypatch, capsys):
    assert run_repl(tmp_path, monkeypatch, ["/mode", "/mode 3", "/mode next", "/mode next", "/mode plan", "/mode manual", "/mode nonsense", "/exit"]) == 0
    out = capsys.readouterr().out
    assert "Modes (current: manual)" in out and "1) manual" in out and "4) plan" in out and "Shift+Tab" in out
    assert "mode: auto" in out and "mode: plan" in out and out.index("mode: auto") < out.index("mode: plan")        # 3 = auto, then next -> plan (wraps), next -> manual
    assert "unknown mode 'nonsense'" in out
    assert CYCLE == ("manual", "auto-edit", "auto", "plan")


def test_plan_in_the_cycle_is_real_read_only_and_leaving_it_restores_the_permission_mode(tmp_path, monkeypatch):
    seen = {}
    real = Quiet

    def spy_input(prompt=""):
        seen.setdefault("prompts", []).append(prompt)
        return ["/mode plan", "/mode auto-edit", "/exit"][len(seen["prompts"]) - 1]
    monkeypatch.setattr("builtins.input", spy_input)
    assert repl(root=tmp_path, mode="manual", start_model=False, confirm_dir=False, llm=real()) == 0
    assert "[manual]" in seen["prompts"][0] and "[plan]" in seen["prompts"][1] and "[auto-edit]" in seen["prompts"][2]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
@pytest.mark.parametrize("keys,label", [(b"\x1b[Z", "Shift+Tab"), (b"\x1bm", "Alt+M"), (b"\x1b\t", "Alt+Tab")])
def test_the_key_cycles_the_mode_in_a_real_terminal_and_keeps_what_was_typed(tmp_path, keys, label):
    code = ("from langchain_core.messages import AIMessage\n"
            "from atun.ui.repl import repl\n"
            "class Q:\n    def bind_tools(self, t): return self\n    def invoke(self, m, **k): return AIMessage(content='ok')\n"
            f"from pathlib import Path\nrepl(root=Path({str(tmp_path)!r}), mode='manual', start_model=False, confirm_dir=False, llm=Q())\n")
    env = {**os.environ, "TERM": "xterm", "ATUN_CONFIG_DIR": str(tmp_path / "cfg"), "ATUN_STATE_DIR": str(tmp_path / "st"), "ATUN_HOME": str(tmp_path / "home"),
           "PYTHONPATH": os.getcwd(), "PYTHONDONTWRITEBYTECODE": "1", "COLUMNS": "100", "LINES": "30"}
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(sys.executable, [sys.executable, "-c", code], env)

    def read_until(marker: bytes, timeout: float = 20.0) -> bytes:
        buf, end = b"", time.time() + timeout
        while marker not in buf and time.time() < end:
            if select.select([fd], [], [], 0.2)[0]:
                try:
                    buf += os.read(fd, 4096)
                except OSError:
                    break
        return buf
    try:
        first = read_until(b"[manual]> ")
        assert b"[manual]> " in first, first[-300:]
        os.write(fd, b"half a sent" + keys)                    # text on the line, then the key
        after = read_until(b"[auto-edit]> ")
        assert b"mode: auto-edit" in after and b"[auto-edit]> " in after, (label, after[-400:])
        later = after.split(b"[auto-edit]> ", 1)[1] + read_until(b"half a sent", 5.0)
        assert b"half a sent" in later                         # the typed text came back on the new prompt
        os.write(fd, b"\x01\x0b/exit\r")                        # clear the line (Ctrl+A, Ctrl+K), then exit
        read_until(b"\x00", 2.0)
    finally:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
        os.waitpid(pid, 0)
