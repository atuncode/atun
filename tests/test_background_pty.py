"""The background behaviour in a real terminal (a pseudo-terminal rendered by a terminal emulator): what the user sees and can do."""
import pytest

pytest.importorskip("pyte")
from tests.test_dock import H, Term, W, ready  # noqa: E402


def reach_the_slow_command(t):
    """Get to the turn whose command prints install-step-1..3, one per second (see the scripted model in test_dock)."""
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
    assert t.wait_for("install-step-1", timeout=10)


def test_ctrl_c_keeps_it_working_answers_what_it_is_doing_and_goes_on_watching(tmp_path):
    t = Term(tmp_path, mode="auto")
    try:
        reach_the_slow_command(t)
        t.send("\x03")                                                                       # a real Ctrl+C on the terminal
        assert t.wait_for("It keeps working in the background.")
        assert ready(t)                                                                      # the input box is there, with the cursor in it
        t.send("what are you doing?\r")
        assert t.wait_for("latest output: install-step-")                                    # answered from what it is doing right now
        t.settle()
        L = t.lines()
        assert L[H - 4] == "─" * W and L[H - 2] == "─" * W and L[H - 3].startswith("❯")
        assert "Now: running `for i in 1 2 3" in t.text() and "Working for" in t.text()
        t.send("\r")                                                                         # Enter on an empty box: keep watching
        assert t.wait_for("slow done", timeout=20)
        t.settle()
        assert "interrupted" not in t.text()                                                 # it was never stopped: it finished by itself
    finally:
        t.close()


def test_bg_frees_the_prompt_shows_the_work_in_the_footer_and_announces_the_result(tmp_path):
    t = Term(tmp_path, mode="auto")
    try:
        reach_the_slow_command(t)
        t.send("\x03")
        assert t.wait_for("It keeps working in the background.") and ready(t)
        t.send("/bg\r")
        assert t.wait_for("left running in the background")
        assert ready(t)
        assert t.wait_for("● working", timeout=5)                                            # the footer says it is busy
        assert "● working" in t.lines()[H - 1]
        t.send("status\r")                                                                   # a question while it is detached
        assert t.wait_for("the agent is still working on:")
        t.settle()
        assert t.wait_for("slow done", timeout=20)                                           # announced while the user sits at the box: nothing to press
        t.settle()
        L = t.lines()
        assert "● working" not in L[H - 1] and L[H - 4] == "─" * W and L[H - 3].startswith("❯")
        assert "interrupted" not in t.text()
    finally:
        t.close()


def test_stop_from_the_menu_ends_the_turn_and_continue_resumes_it(tmp_path):
    t = Term(tmp_path, mode="auto")
    try:
        reach_the_slow_command(t)
        t.send("\x03")
        assert t.wait_for("It keeps working in the background.") and ready(t)
        t.send("/stop\r")
        assert t.wait_for("stopped early: the user interrupted it", timeout=20)
        t.settle()
        assert t.lines()[H - 3].startswith("❯") and not t.exited
        t.send("continue\r")
        assert t.wait_for("slow done", timeout=30)                                           # the scripted model's next reply: the turn went on
    finally:
        t.close()
