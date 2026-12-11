"""A running task keeps the input box usable (real terminal, rendered by a terminal emulator): messages typed meanwhile are queued for the agent,
its steps show up live, its questions are asked right there, Ctrl+O shows what it does, Ctrl+C twice stops the AGENT and not atun."""
import pytest

pytest.importorskip("pyte")
from tests.test_dock import H, Term, ready  # noqa: E402


def start_the_slow_run(t):
    """Get to the turn whose command prints install-step-1..3, one per second; returns once the box is free again while it works."""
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
    assert t.wait_for("working: type below", timeout=10)
    assert ready(t)                                                                         # the input box is there, with the cursor in it


def test_a_message_typed_while_it_works_is_queued_for_the_agent(tmp_path):
    t = Term(tmp_path, mode="auto", live="1")
    try:
        start_the_slow_run(t)
        assert "● working" in t.lines()[H - 1]                                               # the footer says it is busy
        t.send("please also add tests\r")
        assert t.wait_for("queued for the agent")
        assert "please also add tests" in t.text()                                           # the message stays in the conversation
        assert t.wait_for("slow done", timeout=25)                                           # the turn finishes by itself
        t.settle()
        assert "1 message you typed were passed to it" in t.text() and not t.exited
        assert t.lines()[H - 3].startswith("❯") and "● working" not in t.lines()[H - 1]       # box free, no longer busy
    finally:
        t.close()


def test_a_progress_question_is_answered_at_once_and_not_queued(tmp_path):
    t = Term(tmp_path, mode="auto", live="1")
    try:
        start_the_slow_run(t)
        t.send("what are you doing?\r")
        assert t.wait_for("Working for")                                                     # answered from what it is doing right now
        assert "queued for the agent" not in t.text()
        assert t.wait_for("slow done", timeout=25)
    finally:
        t.close()


def test_ctrl_o_while_it_works_shows_the_steps_and_follows_the_rest_expanded(tmp_path):
    t = Term(tmp_path, mode="auto", live="1")
    try:
        start_the_slow_run(t)
        t.send("\x0f")                                                                       # Ctrl+O
        assert t.wait_for("following it live")
        assert "run_shell" in t.text() or "run" in t.text()
        t.send("\x0f")
        assert t.wait_for("collapsed again")
        assert t.wait_for("slow done", timeout=25)
    finally:
        t.close()


def test_ctrl_c_twice_stops_the_agent_but_atun_stays_open(tmp_path):
    t = Term(tmp_path, mode="auto", live="1")
    try:
        start_the_slow_run(t)
        t.send("\x03")
        t.settle(quiet=0.3)
        t.send("\x03")
        assert t.wait_for("stopping: what was done so far is kept", timeout=10)
        assert t.wait_for("stopped early", timeout=25)
        t.settle()
        assert not t.exited and t.lines()[H - 3].startswith("❯")                             # atun is still there, the prompt is free
        t.send("continue\r")
        assert t.wait_for("slow done", timeout=30)                                           # and the work can be resumed
    finally:
        t.close()


def test_a_permission_question_appears_inline_and_the_work_goes_on(tmp_path):
    t = Term(tmp_path, mode="manual", live="1")                                              # manual: the command needs approval
    try:
        assert t.wait_for("Use this directory?")
        t.send("\r")
        assert t.wait_for("/help · Shift+Tab mode") and ready(t)
        t.send("one\r")
        assert t.wait_for("Hello from the model.")
        t.settle()
        t.send("two\r")
        assert t.wait_for("line 60 of a long answer")
        t.settle()
        t.send("run the install\r")
        assert t.wait_for("? run:", timeout=20)                                              # the question is asked here, nobody had to type /fg
        t.send("y\r")
        assert t.wait_for("slow done", timeout=30)
    finally:
        t.close()


CHILD_TOKENS = r"""
import sys
sys.path.insert(0, {root!r})
from pathlib import Path
from langchain_core.messages import AIMessage
from tests.fakes import ScriptedLLM, say
from atun.ui.repl import repl
first = AIMessage(content="Let me run the slow install now.", tool_calls=[{{"name": "run_shell", "args": {{"command": "for i in 1 2 3; do echo install-step-$i; sleep 1; done"}}, "id": "c1", "type": "tool_call"}}], usage_metadata={{"input_tokens": 4321, "output_tokens": 87, "total_tokens": 4408}})
repl(root=Path({proj!r}), mode={mode!r}, llm=ScriptedLLM([first, say("all done")]), start_model=False, confirm_dir=True)
"""


def test_the_model_s_messages_and_token_counts_are_shown_while_it_works(tmp_path):
    t = Term(tmp_path, mode="auto", live="1", child=CHILD_TOKENS)
    try:
        assert t.wait_for("Use this directory?")
        t.send("\r")
        assert t.wait_for("/help · Shift+Tab mode") and ready(t)
        t.send("go\r")
        assert t.wait_for("working: type below", timeout=10)
        assert t.wait_for("› Let me run the slow install now.", timeout=10)               # what the model says as it works is in the conversation
        assert t.wait_for("↑4.3k", timeout=10)                                            # and the footer shows the tokens it has used so far
        assert "↓87" in t.lines()[H - 1] or "↓87" in t.text()
        t.send("also add tests\r")
        assert t.wait_for("queued for the agent")
        assert t.wait_for("the agent has read your message: also add tests", timeout=25)   # confirmed when it actually reaches the model
        assert t.wait_for("all done", timeout=25)
    finally:
        t.close()
