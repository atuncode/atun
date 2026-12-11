"""An agent that does not get stuck: long commands show progress and can be interrupted, a turn that stops early keeps its work and can be
continued, crashes and hang-ups lose nothing, verification does not loop on a problem it cannot fix."""
import os
import signal
import sys
import threading
import time

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from atun.core import verify
from atun.core.agent import STOP_REASONS, ProjectAgent
from atun.core.loop import AgentLoop, Hangup
from atun.core.sessions import list_sessions, load_session, restore_session
from atun.runtime import deps
from atun.runtime.session import Session
from atun.runtime.shell import PersistentShell, supported
from atun.security.permissions import auto_ok
from atun.tools.shell import command_timeout
from atun.ui.status import Progress, apply_event, render
from atun.ui.transcript import Transcript
from tests.fakes import ScriptedLLM, call, say

needs_bash = pytest.mark.skipif(not supported(), reason="needs bash")


# ------------------------------------------------------------------ long commands: live output, interruption, sensible limits
@needs_bash
def test_output_lines_arrive_while_the_command_is_still_running(tmp_path):
    sh = PersistentShell(tmp_path)
    seen = []
    t0 = time.time()
    res = sh.run("printf 'one\\n'; sleep 0.6; printf 'two\\n'; sleep 0.2; printf 'three\\n'", on_line=lambda l: seen.append((l, time.time() - t0)))
    sh.close()
    assert [l for l, _ in seen] == ["one", "two", "three"] and seen[0][1] < 0.5 and res.code == 0       # "one" was shown before the command ended
    assert "one" in res.output and "three" in res.output and "__ATUN_" not in res.output
    assert not any("__ATUN_" in l for l, _ in seen)


@needs_bash
def test_ctrl_c_kills_the_running_command_and_the_next_one_works(tmp_path):
    sh = PersistentShell(tmp_path)
    pidfile = tmp_path / "pid"
    threading.Timer(0.6, lambda: os.kill(os.getpid(), signal.SIGINT)).start()
    with pytest.raises(KeyboardInterrupt):
        sh.run(f"echo $$ > {pidfile}; sleep 30")
    assert not sh.alive()                                                                              # the shell was killed with its command
    pid = int(pidfile.read_text())
    time.sleep(0.3)
    with pytest.raises(OSError):
        os.kill(pid, 0)                                                                                # the command's shell no longer exists
    res = sh.run("echo still works")
    sh.close()
    assert res.code == 0 and "still works" in res.output


def test_installs_and_test_suites_get_longer_limits_and_package_managers_ask_in_auto_mode():
    assert command_timeout("apt-get install -y texlive-latex-base", 120) == 1800 and command_timeout("sudo apt install pandoc", 120) == 1800
    assert command_timeout("pip install -r requirements.txt", 120) == 1800 and command_timeout("npm install", 120) == 1800
    assert command_timeout("docker build -t x .", 120) == 1800 and command_timeout("playwright install chromium", 120) == 1800
    assert command_timeout("pytest -q", 120) == 900 and command_timeout("make test", 120) == 900 and command_timeout("go test ./...", 120) == 900
    assert command_timeout("ls -la", 120) == 120 and command_timeout("cat README.md", 300) == 300 and command_timeout("pip install x", 4000) == 4000
    for cmd in ("apt install texlive-latex-base", "apt-get install -y pandoc", "sudo dnf install gcc", "brew install node", "apk add curl",
                "apt remove nginx", "apt-get -y upgrade", "pacman -S vim", "snap install code"):
        assert not auto_ok(cmd), cmd                                                                   # auto mode never changes the system's packages unasked
    assert auto_ok("apt list --installed") and auto_ok("dpkg -l") and auto_ok("ls")


def test_the_status_line_shows_the_latest_output_line_of_the_running_command():
    p = Progress(started=0, seed=0)
    apply_event(p, {"type": "tool_start", "name": "run_shell", "args": {"command": "apt install texlive"}})
    apply_event(p, {"type": "tool_output", "line": "Setting up   texlive-base (2023.20240207-1) ..."})
    line = render(p, now=45, frame=0)
    assert "Running apt install texlive" in line and "45s" in line and "Setting up texlive-base (2023.20240207-1) ..." in line
    apply_event(p, {"type": "tool_end"})
    assert "Setting up" not in render(p, now=46, frame=1)                                              # cleared when the step ends
    apply_event(p, {"type": "tool_start", "name": "run_shell", "args": {"command": "x"}})
    apply_event(p, {"type": "tool_output", "line": "y" * 500})
    assert len(render(p, now=3, frame=0)) < 200                                                        # cut to the window


def test_a_log_attached_to_a_step_is_part_of_its_expanded_output():
    t = Transcript()
    t.begin_turn()
    st = t.begin("doc_write", {"path": "a.pdf"})
    t.attach("install chromium (ok, 38s)", "line 1\nline 2\nDownloading chromium 100%")
    t.finish("created a.pdf: designed pdf, 3 pages")
    full = t.full(st)
    assert "created a.pdf" in full and "--- install chromium (ok, 38s) ---" in full and "Downloading chromium 100%" in full
    t2 = Transcript()
    assert t2.attach("x", "y") is None                                                                # nothing to hang it on: no crash


# ------------------------------------------------------------------ installers: visible and expandable
def test_the_installer_output_streams_line_by_line_and_the_whole_log_is_kept(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    events = []
    s.on_progress = events.append
    script = "import sys,time\nfor i in range(3):\n    print(f'Unpacking part {i} ...', flush=True); time.sleep(0.15)\nprint('done', file=sys.stderr, flush=True)\n"

    def work():
        ok, tail = deps._run([sys.executable, "-c", script], lambda m: None)
        return ok
    assert deps._visible(s, "apt-get install texlive", work) is True
    lines = [e["line"] for e in events if e["type"] == "tool_output"]
    assert lines == ["Unpacking part 0 ...", "Unpacking part 1 ...", "Unpacking part 2 ...", "done"]          # stdout and stderr, in order, live
    log = next(e for e in events if e["type"] == "tool_log")
    assert log["title"].startswith("apt-get install texlive (ok,") and log["text"].splitlines()[0] == "Unpacking part 0 ..." and log["ok"] is True
    assert deps._TAIL is None                                                                          # the hook is removed afterwards


def test_a_failed_or_slow_installer_is_reported_and_stopped(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    events = []
    s.on_progress = events.append
    assert deps._visible(s, "pip install nothing", lambda: deps._run([sys.executable, "-c", "import sys; print('boom'); sys.exit(3)"], lambda m: None)[0]) is False
    assert "FAILED" in next(e for e in events if e["type"] == "tool_log")["title"] and "pip install nothing" in next(e for e in events if e["type"] == "tool_log")["title"]
    t0 = time.time()
    ok, why = deps._run([sys.executable, "-c", "import time; time.sleep(30)"], lambda m: None, timeout=1)
    assert not ok and "timed out" in why and time.time() - t0 < 10                                      # killed, not left running


# ------------------------------------------------------------------ interruption, crashes, hang-ups: the work is kept
class Interrupting(ScriptedLLM):
    """A model that is 'interrupted' (Ctrl+C) on its n-th call."""

    def __init__(self, replies, at, exc=KeyboardInterrupt):
        super().__init__(replies)
        self.at, self.exc, self.n = at, exc, 0

    def invoke(self, messages, **kw):
        self.n += 1
        if self.n == self.at:
            raise self.exc()
        return super().invoke(messages, **kw)


def test_ctrl_c_during_a_turn_keeps_the_work_so_far_and_records_why_it_stopped(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    s = Session(root=tmp_path, mode="auto")
    a = ProjectAgent(s, llm=Interrupting([call("read_file", path="a.py"), say("never reached")], at=2))
    out = a.ask("look at a.py")
    assert out == "(interrupted by you)" and a.last_stop == "interrupted"
    kinds = [m.type for m in a.history]
    assert kinds[0] == "human" and "ai" in kinds and "tool" in kinds                                    # the call and its result were kept
    assert any("x = 1" in str(m.content) for m in a.history if m.type == "tool")


def test_the_interrupt_stops_what_was_running_and_a_hangup_is_told_apart(tmp_path):
    stopped = []
    loop = AgentLoop(Interrupting([], at=1), [], "s", budget_tokens=10**5, on_interrupt=lambda: stopped.append(1))
    res = loop.run([HumanMessage(content="go")])
    assert res.stop == "interrupted" and stopped == [1]
    loop2 = AgentLoop(Interrupting([], at=1, exc=Hangup), [], "s", budget_tokens=10**5)
    assert loop2.run([HumanMessage(content="go")]).stop == "hangup"
    steps = []
    loop3 = AgentLoop(ScriptedLLM([call("todo_write", tasks="- [ ] a"), say("done")]), [], "s", budget_tokens=10**5, on_step=steps.append)
    loop3.run([HumanMessage(content="go")])
    assert len(steps) == 1 and any(m.type == "ai" for m in steps[0])                                    # checkpointed after the tool round


def test_an_unexpected_error_inside_the_loop_does_not_throw_the_turn_away(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("x = 1\n")
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=ScriptedLLM([call("read_file", path="a.py"), say("ok")]))
    real = AgentLoop._loop

    def exploding(self, res):
        res.messages.append(AIMessage(content="half done work"))
        raise RuntimeError("a bug in the loop")
    monkeypatch.setattr(AgentLoop, "_loop", exploding)
    out = a.ask("go")
    assert "internal error RuntimeError: a bug in the loop" in out and "/continue" in out and a.last_stop == "crashed"
    assert any("half done work" in str(m.content) for m in a.history)                                  # the progress is in the history
    monkeypatch.setattr(AgentLoop, "_loop", real)


def test_the_next_message_knows_the_previous_turn_did_not_finish_and_continue_says_why(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    s.todos[:] = [{"text": "write the tests", "status": "doing"}, {"text": "update docs", "status": "pending"}, {"text": "scan", "status": "done"}]
    llm = ScriptedLLM([say("Resumed and finished.")])
    a = ProjectAgent(s, llm=llm)
    a.last_stop = "loop_detected"
    p = a.resume_prompt("use pytest -x this time")
    assert p.startswith("Continue") and STOP_REASONS["loop_detected"] in p and "write the tests [doing]" in p and "update docs [pending]" in p
    assert "scan" not in p and "The user adds: use pytest -x this time" in p
    for t in s.todos:
        t["status"] = "done"                      # (an open todo list would make the loop push it on instead of stopping)
    assert a.ask(p) == "Resumed and finished." and a.last_stop == "done"
    sent = "\n".join(str(m.content) for m in llm.seen[0])
    assert "previous turn did not finish" not in sent                                                  # a resume request does not carry the note twice
    llm2 = ScriptedLLM([say("fine")])
    b = ProjectAgent(s, llm=llm2)
    b.last_stop = "max_steps"
    b.ask("something else")
    assert "your previous turn did not finish: it reached the limit of steps" in "\n".join(str(m.content) for m in llm2.seen[0])


def test_a_crash_between_steps_leaves_a_checkpoint_that_the_next_start_can_continue(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    s = Session(root=tmp_path, mode="auto")
    a = ProjectAgent(s, llm=ScriptedLLM([call("read_file", path="a.py"), call("read_file", path="a.py"), say("ok")]), persist=True)
    seen = {}
    real = a._checkpoint

    def spy(messages):
        a._saved_at = 0.0                                                                              # (the two-second throttle would skip the second one)
        real(messages)
        seen["data"] = load_session(a.session_id)
    a._checkpoint = spy
    a.ask("read it twice")
    mid = seen["data"]
    assert mid["in_progress"] is True                                                                  # saved while the turn was running...
    final = load_session(a.session_id)
    assert final["in_progress"] is False and final["last_stop"] == "done"                              # ...and marked finished at the end
    b = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=ScriptedLLM([]))
    restore_session(b, dict(mid, in_progress=True))
    assert b.last_stop == "crashed" and [m.type for m in b.history][0] == "human"
    assert list_sessions(tmp_path)[0].id == a.session_id


# ------------------------------------------------------------------ verification that does not loop on what it cannot fix
def test_documentation_and_example_changes_do_not_run_the_projects_test_suite(tmp_path, monkeypatch):
    (tmp_path / "docs" / "lld").mkdir(parents=True)
    (tmp_path / "docs" / "lld" / "gen.py").write_text("print('hi')\n")
    monkeypatch.setattr(verify, "detect_test_command", lambda root: "false")                          # would fail if it were run
    rep = verify.run(Session(root=tmp_path, mode="auto"), [], ["docs/lld/gen.py"], "Done.", mode="fast")
    assert rep is not None and not rep.failed and any("tests not run: only documentation" in l for _ok, l in rep.render())


def test_failing_tests_are_named_for_the_model(tmp_path, monkeypatch):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("def f():\n    return 1\n")
    (tmp_path / "test_m.py").write_text("from pkg.m import f\n\ndef test_ok():\n    assert f() == 1\n\ndef test_broken():\n    assert f() == 2\n")
    monkeypatch.setattr(verify, "detect_test_command", lambda root: f"{sys.executable} -m pytest -q -x -p no:cacheprovider")
    rep = verify.run(Session(root=tmp_path, mode="auto"), [], ["pkg/m.py"], "Done.", mode="fast")
    assert rep is not None and rep.failed
    assert any("failing: FAILED test_m.py::test_broken" in p for p in rep.problems)


def test_verification_stops_retrying_when_the_same_problems_come_back(tmp_path, monkeypatch):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("x = 1\n")
    calls = []

    def always_failing(sess, msgs, changed, final, emit, mode=None, edits_since=0):
        calls.append(1)
        r = verify.Report()
        r.failed, r.problems = True, ["`pytest` exits 1: the same failure"]
        return r
    monkeypatch.setattr(verify, "run", always_failing)
    llm = ScriptedLLM([call("write_file", path="pkg/m.py", content="x = 2\n"), say("I changed it."), say("Tried again."), say("And again."), say("More.")])
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm)
    a.ask("change m", verify=True)
    assert len(calls) == 2 and a.last_stop == "verification_failed"                                   # one retry, then it says so instead of looping


# ------------------------------------------------------------------ the terminal commands
@pytest.fixture
def drive(monkeypatch, capsys):
    from atun.ui.repl import repl

    def run(root, inputs, llm):
        it = iter(inputs)

        def fake_input(prompt=""):
            try:
                v = next(it)
            except StopIteration:
                raise EOFError from None
            print(prompt + v)
            return v
        monkeypatch.setattr("builtins.input", fake_input)
        repl(root=root, mode="auto", llm=llm, start_model=False, confirm_dir=False)
        return capsys.readouterr().out
    return run


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    (d / "a.py").write_text("x = 1\n")
    return d


def test_continue_after_an_interrupt_resumes_and_a_plain_word_works_too(drive, proj):
    llm = Interrupting([call("read_file", path="a.py"), say("Finished the job.")], at=2)
    out = drive(proj, ["read a.py and summarise", "continue", "/continue", "/exit"], llm)
    assert "stopped early: the user interrupted it" in out and "/continue" in out
    assert "Finished the job." in out                                                                  # the plain word resumed the work
    assert "nothing to continue" in out                                                                # a second /continue after it finished
    resumed = "\n".join(str(m.content) for m in llm.seen[-1])
    assert "Continue the task you were working on" in resumed and "interrupted it (Ctrl+C)" in resumed


def test_the_word_continue_is_a_normal_message_when_nothing_stopped_early(drive, proj):
    llm = ScriptedLLM([say("ok then")])
    out = drive(proj, ["continue", "/exit"], llm)
    assert "ok then" in out and "stopped early" not in out
    assert "continue" in "\n".join(str(m.content) for m in llm.seen[0])


def test_restart_keeps_the_conversation_and_resets_the_runtime(drive, proj):
    llm = ScriptedLLM([say("first answer"), say("second answer")])
    out = drive(proj, ["hello", "/restart", "again", "/exit"], llm)
    assert "restarted:" in out and "the conversation and your files are untouched" in out and "second answer" in out
    assert "hello" in "\n".join(str(m.content) for m in llm.seen[-1])                                 # the first message is still in the history
