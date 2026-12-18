"""What the person sees while the agent works: one line per step, one line per nudge, a readable task list, and a Ctrl+O that is a switch."""
import re

from langchain_core.messages import AIMessage

from atun.ui.transcript import COLLAPSE_NOTE, FOLLOW_NOTE, Transcript, expand_press, header
from tests.fakes import ScriptedLLM, call, say
from tests.test_repl import drive, proj  # noqa: F401  (fixtures)


def lines_with(out: str, needle: str):
    return [ln for ln in out.splitlines() if needle in ln]


def test_a_silent_step_is_one_line_in_plain_words(drive, proj):  # noqa: F811
    llm = ScriptedLLM([call("read_file", path="a.py"), say("It sets x to 1.")])
    code, out = drive(proj, ["what is in a.py", "/exit"], llm=llm, mode="auto")
    step = lines_with(out, "[1]")
    assert len(step) == 1 and "reading a.py" in step[0]
    assert "↳" not in out                                        # the second, duplicate line for the same action is gone
    assert len(lines_with(out, "a.py")) <= 3                      # the step line, the prompt echo, nothing repeated


def test_when_the_model_says_what_it_does_the_step_keeps_its_short_header(drive, proj):  # noqa: F811
    narrated = AIMessage(content="I will read a.py to see the value.", tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "n1", "type": "tool_call"}])
    llm = ScriptedLLM([narrated, say("x is 1.")])
    code, out = drive(proj, ["look", "/exit"], llm=llm, mode="auto")
    assert lines_with(out, "I will read a.py to see the value.")        # its own words are shown
    assert len(lines_with(out, "[1]")) == 1 and "read a.py" in lines_with(out, "[1]")[0]


def test_a_task_list_update_shows_the_list_once_without_raw_arguments(drive, proj):  # noqa: F811
    llm = ScriptedLLM([call("todo_write", tasks="- [x] read the code\n- [x] fix it\n- [x] run the build"), say("All three are done.")])
    code, out = drive(proj, ["plan it", "/exit"], llm=llm, mode="auto")
    assert "tasks='" not in out and "tasks=" not in out
    assert out.count("Todo list: 3/3 done") == 1                    # printed once for the update (a finished list triggers no nudge)
    assert re.search(r"1\. ✔ read the code", out) and re.search(r"2\. ✔ fix it", out) and re.search(r"3\. ✔ run the build", out)
    assert len(lines_with(out, "[1]")) == 1 and "task list" in lines_with(out, "[1]")[0]


def test_a_todo_nudge_is_one_line_plus_the_list_not_two_messages(drive, proj):  # noqa: F811
    llm = ScriptedLLM([call("todo_write", tasks="- [ ] a\n- [ ] b"), say("planned"), call("todo_write", tasks="- [x] a\n- [x] b"), say("all done")])
    code, out = drive(proj, ["do a and b", "/exit"], llm=llm, mode="auto")
    nudges = lines_with(out, "keeping it going")
    assert len(nudges) == 1 and "2 todo item(s) still open" in nudges[0] and "1/3" in nudges[0]
    assert "still open: continuing" not in out and "telling the model to continue" not in out
    assert out.count("Todo list: 0/2 done") >= 1                    # the list is shown with the nudge, with the current statuses
    assert "all done" in out
    rows = [ln for ln in out.splitlines() if "1. ☐ a" in ln]
    assert len(rows) >= 2 and len({ln[:len(ln) - len(ln.lstrip())] for ln in rows}) == 1        # the list looks the same wherever it appears


def test_an_empty_ending_says_it_asks_for_the_report(drive, proj):  # noqa: F811
    llm = ScriptedLLM([call("list_dir", path="."), say(""), say("The folder has a.py.")])
    code, out = drive(proj, ["what is here", "/exit"], llm=llm, mode="auto")
    assert lines_with(out, "asking it for the report") and "The folder has a.py." in out


# ---- Ctrl+O -----------------------------------------------------------------
def test_ctrl_o_while_working_is_a_switch_that_never_prints_the_same_step_twice():
    tr = Transcript()
    assert tr.collapsed
    assert expand_press(tr, working=True) == (True, FOLLOW_NOTE) and not tr.collapsed        # start following: show what happened so far
    assert expand_press(tr, working=True) == (False, COLLAPSE_NOTE) and tr.collapsed         # collapse: nothing is printed again
    assert expand_press(tr, working=True) == (True, FOLLOW_NOTE) and not tr.collapsed
    assert expand_press(tr, working=True) == (False, COLLAPSE_NOTE)


def test_ctrl_o_when_idle_just_shows_the_steps_and_toggles_nothing():
    tr = Transcript()
    for _ in range(3):
        assert expand_press(tr, working=False) == (True, "") and tr.collapsed


def test_header_never_dumps_raw_task_text():
    assert header("todo_write", {"tasks": "- [x] Review codebase (front + transcribe.py)\n- [ ] more"}) == "update the task list"
