"""Ctrl+C while the agent works does not kill it: it keeps going, and the user can ask about it, steer it, leave it in the background or stop it;
background agents; questions from a detached agent wait for the user. Driven through the real REPL with real threads and a real SIGINT."""
import os
import signal
import threading
import time

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from atun.ui.repl import repl
from tests.fakes import call, say


class Brain:
    """A model for these tests: the main conversation's replies in order (each call takes `pause` seconds, so something can happen while it
    works), the side answers ("You are the voice of a coding agent..."), and a second conversation (a background agent) told apart by the
    marker in its first message."""

    def __init__(self, replies, side=(), pause=0.0, child_marker=None, child_replies=()):
        self.replies, self.side, self.pause = list(replies), list(side), pause
        self.child_marker, self.child_replies = child_marker, list(child_replies)
        self.main_calls, self.side_calls, self.child_calls = [], [], []
        self.lock = threading.Lock()
        self.entered = threading.Event()    # set the instant the first main-conversation call truly starts (see `drive`'s "sigint" handling)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        # Any human message, not just the first: a forked child inherits the parent's whole history (the marker is in
        # its own appended task, after everything the parent already said), and a resumed child's later turn carries
        # the marker only in its own earlier (inherited-from-itself) turn, not in the newest message.
        humans = [str(m.content) for m in messages if isinstance(m, HumanMessage)]
        is_child = bool(self.child_marker) and any(self.child_marker in h and "[Background work" not in h for h in humans)
        if str(messages[0].content).startswith("You are the voice of a coding agent"):
            self.side_calls.append(messages)
            return AIMessage(content=self.side.pop(0) if self.side else "(no side answer scripted)")
        if is_child:      # (the main conversation carries the job's note, which can echo the marker text; excluded above)
            self.child_calls.append(messages)
            time.sleep(0.3)
            return self.child_replies.pop(0) if self.child_replies else AIMessage(content="child done")
        with self.lock:
            self.main_calls.append(messages)
        self.entered.set()
        time.sleep(self.pause)
        return self.replies.pop(0) if self.replies else AIMessage(content="(no more replies)")


@pytest.fixture
def drive(monkeypatch, capsys):
    monkeypatch.setenv("ATUN_THREADED", "1")                              # turns run in a worker thread, as on a real terminal

    def run(root, entries, llm, mode="auto"):
        it = iter(entries)

        def fake_input(prompt=""):
            try:
                e = next(it)
            except StopIteration:
                raise EOFError from None
            if isinstance(e, tuple):
                if e[0] == "sigint":                                       # "Ctrl+C" arrives a moment after the model call is genuinely under way
                    def fire(delay=e[1]):
                        llm.entered.wait(10)      # don't race the worker thread's startup (context building, tool loading): wait for proof it began
                        time.sleep(delay)
                        os.kill(os.getpid(), signal.SIGINT)
                    threading.Thread(target=fire, daemon=True).start()
                    e = e[2]
                else:                                                      # ("sleep", seconds, text): the user thinks for a while first
                    time.sleep(e[1])
                    e = e[2]
            print(prompt + e)
            return e
        monkeypatch.setattr("builtins.input", fake_input)
        repl(root=root, mode=mode, llm=llm, start_model=False, confirm_dir=False)
        return capsys.readouterr().out
    return run


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    (d / "a.py").write_text("x = 1\n")
    return d


def texts(calls):
    return ["\n".join(str(m.content) for m in msgs) for msgs in calls]


def test_ctrl_c_does_not_stop_the_work_and_a_status_question_is_answered_from_what_it_is_doing(drive, proj):
    brain = Brain([say("All done.")], pause=1.5)
    out = drive(proj, [("sigint", 0.4, "do the long task"), "what are you doing?", "", "/exit"], brain)
    assert "It keeps working in the background." in out and "Working for" in out and "thinking about the next step" in out and "'do the long task'" in out
    assert "All done." in out and "interrupted" not in out                                   # it was never interrupted: it finished its answer
    assert len(brain.main_calls) == 1 and not brain.side_calls                                # a status question did not call the model at all


def test_other_questions_go_to_the_model_with_the_facts_and_never_enter_the_conversation(drive, proj):
    brain = Brain([say("Finished.")], side=["I am reading the project first because the plan starts there."], pause=1.5)
    out = drive(proj, [("sigint", 0.4, "review the project"), "why are you reading the project first?", "", "/exit"], brain)
    assert "I am reading the project first because the plan starts there." in out and "Finished." in out
    assert len(brain.side_calls) == 1 and "FACTS about the work in progress" in texts(brain.side_calls)[0]
    assert not any("why are you reading" in t for t in texts(brain.main_calls))              # the question stayed out of the agent's conversation


def test_a_plain_instruction_while_detached_is_steered_without_needing_tell(drive, proj):
    """A message typed while the agent runs detached (after Ctrl+C -> left in the background) is an instruction, not a
    question, when it isn't phrased as one: it must reach the running turn exactly like /tell does, not be silently
    answered as a side question and discarded. Regression test for a bug where any plain text typed in this state
    (anything not starting with "/") fell straight to side_answer() and never reached the agent at all."""
    brain = Brain([call("todo_write", tasks="- [x] a"), say("Done, with pytest -x.")], pause=2.5)
    out = drive(proj, [("sigint", 0.4, "run the checks"), "use pytest -x for the next run", "", "/exit"], brain)
    assert "sent: it sees this before its next step" in out and "Done, with pytest -x." in out
    assert len(brain.main_calls) == 2 and "[The user says while you work] use pytest -x for the next run" in texts(brain.main_calls)[1]
    assert not brain.side_calls                                                               # it was never treated as a question


def test_tell_steers_the_running_turn(drive, proj):
    brain = Brain([call("todo_write", tasks="- [x] a"), say("Done, with pytest -x.")], pause=2.5)
    out = drive(proj, [("sigint", 0.4, "run the checks"), "/tell use pytest -x", "", "/exit"], brain)
    assert "sent: it sees this before its next step" in out and "Done, with pytest -x." in out
    assert len(brain.main_calls) == 2 and "[The user says while you work] use pytest -x" in texts(brain.main_calls)[1]
    assert "[The user says while you work]" not in texts(brain.main_calls)[0]


def test_stop_keeps_the_work_and_continue_resumes_it(drive, proj):
    brain = Brain([call("read_file", path="a.py"), say("Resumed and finished.")], pause=1.0)
    out = drive(proj, [("sigint", 0.4, "read a.py then summarise"), "/stop", "continue", "/exit"], brain)
    assert "stopping: what was done so far is kept" in out and "stopped early: the user interrupted it" in out
    assert "Resumed and finished." in out
    last = texts(brain.main_calls)[-1]
    assert "Continue the task you were working on" in last and "interrupted it (Ctrl+C)" in last
    assert "value" not in out and "x = 1" in last                                               # the read that had finished before the stop is in the history


def test_bg_leaves_the_turn_running_frees_the_prompt_and_reports_when_it_finishes(drive, proj):
    brain = Brain([say("The long job is done.")], pause=1.4)
    out = drive(proj, [("sigint", 0.4, "do the long job"), "/bg", ("sleep", 0.2, "how is it going?"), ("sleep", 0.1, "/mode"), ("sleep", 1.4, "/jobs"), "/exit"], brain)
    assert "left running in the background" in out
    assert "the agent is still working on: 'do the long job'" in out and "Working for" in out                                  # a plain question while it runs
    assert "/mode has to wait" in out and "Allowed now:" in out                                                                  # a command that would disturb it is refused
    assert "#1 this conversation" in out
    assert "The long job is done." in out                                                                                        # collected when the prompt came back
    assert out.index("/jobs") < out.index("The long job is done.")


def test_a_background_agent_works_alone_and_its_result_reaches_the_next_turn(drive, proj):
    brain = Brain([say("Here is the summary for you.")], child_marker="investigate the logs", child_replies=[AIMessage(content="The logs show 3 timeouts at 02:00.")])
    out = drive(proj, ["/bg investigate the logs", ("sleep", 1.2, "/jobs"), "/job 1", "summarise it for me", "/exit"], brain)
    assert "background agent #1 started" in out and "never asks you anything" in out
    assert "background agent #1 finished" in out and "The logs show 3 timeouts at 02:00." in out                                 # /job 1 shows its answer
    assert "Here is the summary for you." in out
    main = texts(brain.main_calls)
    assert len(main) == 1 and "[Background work since your last message]" in main[0] and "The logs show 3 timeouts at 02:00." in main[0]
    assert len(brain.child_calls) == 1 and "[Background work" not in texts(brain.child_calls)[0]                                # separate conversations


def test_a_background_agent_in_manual_mode_is_read_only(drive, proj):
    brain = Brain([], child_marker="look around", child_replies=[AIMessage(content="Nothing to report.")])
    out = drive(proj, ["/bg look around", ("sleep", 0.8, "/exit")], brain, mode="manual")
    assert "read-only (you are in manual mode)" in out


def test_a_detached_agent_that_needs_approval_waits_for_the_user_and_continues_after_fg(drive, proj):
    brain = Brain([call("run_shell", command="touch made.txt"), say("Created it, all done.")], pause=0.8)
    out = drive(proj, [("sigint", 0.3, "create made.txt"), "/bg", ("sleep", 1.4, "/status"), "/fg", "y", "/exit"], brain, mode="manual")
    assert "left running in the background" in out
    assert "the agent is waiting for you: run a command" in out and "/fg to answer it" in out
    assert "? run: touch made.txt" in out and (proj / "made.txt").exists()                      # it was asked once the user came back, then it went on
    assert "Created it, all done." in out
    assert out.index("the agent is waiting for you") < out.index("? run: touch made.txt")        # nothing was asked of the user while it was away


def test_exit_while_a_job_runs_stops_it_cleanly(drive, proj):
    brain = Brain([say("never finished")], pause=3.0)
    t0 = time.time()
    out = drive(proj, [("sigint", 0.3, "a very long task"), "/bg", "/exit"], brain)
    assert time.time() - t0 < 12 and "left running in the background" in out


# ------------------------------------------------------------------ the troupe: /bg --fork --name
def test_a_forked_troupe_member_inherits_the_conversation_so_far(drive, proj):
    """A plain /bg starts cold; --fork must hand the child the parent's history as it stood when it was asked, so the
    child's very first message to the model already carries what the main conversation said earlier."""
    brain = Brain([say("Found it: the timeout is in fetch_orders().")], child_marker="write a regression test",
                  child_replies=[AIMessage(content="Added test_fetch_orders_timeout.")])
    out = drive(proj, ["investigate the timeout", ("sleep", 1.2, "/bg --fork --name fixer write a regression test"),
                       ("sleep", 0.6, "/troupe"), "/exit"], brain)
    assert "troupe 'fixer' started" in out and "inherited this conversation" in out
    assert "'fixer' #2" in out                                                                     # /troupe lists it by name
    assert len(brain.child_calls) == 1
    child_text = texts(brain.child_calls)[0]
    assert "investigate the timeout" in child_text                                                 # the earlier, main-conversation turn
    assert "Found it: the timeout is in fetch_orders()." in child_text                             # ...and the model's own earlier reply
    assert "write a regression test" in child_text                                                 # plus its own task


def test_an_unnamed_bg_still_starts_cold_and_is_not_in_the_troupe(drive, proj):
    brain = Brain([], child_marker="look around", child_replies=[AIMessage(content="Nothing to report.")])
    out = drive(proj, ["/bg look around", ("sleep", 0.8, "/troupe"), "/exit"], brain)
    assert "no troupe members" in out                                                              # unnamed: in /jobs, never in /troupe
    assert not any("look around" in t and "investigate" in t for t in texts(brain.child_calls))    # sanity: it still ran


def test_a_named_troupe_members_edit_is_parked_for_approval_instead_of_silently_denied(drive, proj):
    """Before this fix, a background Session never got confirm/confirm_edit wired up, so authorize() always denied
    anything needing approval. A named (--fork) member must go through the same Approvals queue as the main turn."""
    brain = Brain([], child_marker="fix the bug", child_replies=[call("run_shell", command="touch made.txt")])
    out = drive(proj, ["/bg --fork --name fixer fix the bug", ("sleep", 1.0, "/fg"), "y", "/exit"], brain, mode="manual")
    assert "can ask for approval like any other turn" in out
    assert "? run: touch made.txt" in out and (proj / "made.txt").exists()                         # asked, approved, ran: not denied
    assert "DENIED" not in out and "refused" not in out


def test_tell_steers_a_still_running_troupe_member(drive, proj):
    brain = Brain([], child_marker="dig into the logs", child_replies=[AIMessage(content="still looking")])
    out = drive(proj, ["/bg --fork --name scout dig into the logs", ("sleep", 0.1, "/tell scout keep going"), ("sleep", 1.0, "/exit")], brain)
    assert "sent to 'scout': it sees this before its next step" in out                             # steered while it was still alive


def test_tell_resumes_a_finished_troupe_member_with_what_it_already_knows(drive, proj):
    brain = Brain([], child_marker="dig into the logs",
                  child_replies=[AIMessage(content="still looking"), AIMessage(content="found it: timeout at 02:00")])
    out = drive(proj, ["/bg --fork --name scout dig into the logs", ("sleep", 1.0, "/tell scout anything else?"),
                       ("sleep", 1.0, "/job 2"), "/exit"], brain)
    assert "'scout' is back on it" in out                                                          # resumed after it had finished: a new job (#2, no prior turn job here)
    assert "found it: timeout at 02:00" in out
    assert len(brain.child_calls) == 2                                                             # its own two turns, both recognised as the same troupe member
