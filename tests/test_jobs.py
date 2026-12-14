"""The foundation of background work: what the agent is doing (readable from any thread), steering and cancelling a running turn, answering
questions about it without disturbing it, jobs, and questions from a detached worker."""
import threading
import time

from langchain_core.messages import HumanMessage

from atun.core.activity import STATUS_QUESTION, Activity, describe_tool, fmt_duration
from atun.core.agent import ProjectAgent
from atun.core.loop import AgentLoop
from atun.runtime.session import Session
from atun.ui.jobs import Approvals, JobManager
from tests.fakes import ScriptedLLM, call, say


# ------------------------------------------------------------------ what it is doing
def feed(a, *events):
    for e in events:
        a.apply(e)


def test_the_activity_record_follows_the_progress_events_and_reports_in_plain_words():
    a = Activity()
    assert a.report() == "Nothing is running."
    a.begin("run the whole test suite and fix what fails")
    feed(a, {"type": "model_start", "step": 1}, {"type": "model_end", "input": 1200, "output": 80},
         {"type": "tool_start", "name": "read_file", "args": {"path": "a.py"}}, {"type": "tool_end", "name": "read_file", "args": {"path": "a.py"}, "output": "1\tx = 1"},
         {"type": "assistant_text", "text": "Let me run the tests first."},
         {"type": "tool_start", "name": "run_shell", "args": {"command": "pytest -q"}}, {"type": "tool_output", "line": "tests/test_x.py::test_a FAILED"})
    assert a.running and a.now_line() == "running `pytest -q` · tests/test_x.py::test_a FAILED"
    r = a.report([{"text": "fix test_a", "status": "doing"}, {"text": "done thing", "status": "done"}])
    assert "on: 'run the whole test suite and fix what fails'" in r and "Now: running `pytest -q` — latest output: tests/test_x.py::test_a FAILED" in r
    assert "1 tool calls so far (1 reads, 0 edits/writes, 0 commands)" in r and "↑ 1,200 ↓ 80" in r and "✓ reading a.py" in r
    assert "Let me run the tests first." in r and "fix test_a [doing]" in r and "done thing" not in r
    feed(a, {"type": "tool_end", "name": "run_shell", "args": {"command": "pytest -q"}, "output": "[exit 1]\n1 failed"})
    r2 = a.report()
    assert "✗ running `pytest -q`" in r2 and "Last problem: running `pytest -q`: [exit 1]" in r2 and a.now_line() == "thinking"
    a.apply({"type": "user_note", "text": "use -x"})
    assert "You told it: use -x" in a.report()
    a.finish()
    assert not a.running and a.report().startswith("Finished after") and a.now_line() == ""
    a.begin("another")
    assert a.counts == {"reads": 0, "edits": 0, "commands": 0, "other": 0} and not a.notes                    # a new turn starts clean


def test_helpers_and_the_status_question_detector():
    assert describe_tool("doc_write", {"path": "a.pdf"}) == "writing the document a.pdf" and describe_tool("web", {"query": "x"}) == "searching the web for x"
    assert fmt_duration(5) == "5s" and fmt_duration(134) == "2m 14s" and fmt_duration(3700) == "1h 1m"
    for q in ("what are you doing?", "status", "how long will it take", "are you stuck?", "progress?", "?", "so?", "still working", "what's happening", "eta", "how is it going?", "how's it going", "any update", "how are you doing", "how is the build going", "any luck?"):
        assert STATUS_QUESTION.search(q), q
    for q in ("why did you pick pytest?", "is the database schema final?", "can you also add a docstring", "explain the plan"):
        assert not STATUS_QUESTION.search(q), q


# ------------------------------------------------------------------ steering and cancelling a running loop
class Slow(ScriptedLLM):
    """A model whose calls take a while, so something can happen to the loop while it is working."""

    def __init__(self, replies, pause=0.3):
        super().__init__(replies)
        self.pause, self.first_call = pause, threading.Event()

    def invoke(self, messages, **kw):
        self.first_call.set()
        time.sleep(self.pause)
        return super().invoke(messages, **kw)


def test_a_message_sent_while_the_loop_works_reaches_the_model_before_its_next_step():
    llm = Slow([call("todo_write", tasks="- [ ] a"), say("Done, and I used pytest -x as you asked.")])
    loop = AgentLoop(llm, [], "s", budget_tokens=10**5)
    events = []
    loop._progress = events.append
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("res", loop.run([HumanMessage(content="start")])))
    t.start()
    llm.first_call.wait(2)
    loop.steer("use pytest -x")
    t.join(10)
    res = out["res"]
    assert res.stop == "done" and any(e.get("type") == "user_note" and e["text"] == "use pytest -x" for e in events)
    told = [m.content for m in res.messages if m.type == "human" and "[The user says while you work]" in str(m.content)]
    assert told and "use pytest -x" in told[0]                                                                   # in the conversation, so the model answers it
    assert any("use pytest -x" in str(m.content) for call_msgs in llm.seen[1:] for m in call_msgs)              # ...and saw it on its next call


def test_cancel_stops_the_loop_keeps_the_work_and_does_it_from_another_thread(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    s = Session(root=tmp_path, mode="auto")
    llm = Slow([call("read_file", path="a.py"), call("read_file", path="a.py"), call("read_file", path="a.py"), say("never")], pause=0.4)
    a = ProjectAgent(s, llm=llm)
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("out", a.ask("read a lot")))
    t.start()
    llm.first_call.wait(3)
    assert a.busy and a.cancel() is True
    t.join(15)
    assert result["out"] == "(interrupted by you)" and a.last_stop == "interrupted" and not a.busy
    assert any(m.type == "tool" for m in a.history)                                                              # the first read was kept
    assert a.cancel() is False and a.steer("x") is False                                                         # nothing running any more


def test_the_agent_tracks_its_own_activity_during_a_turn(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    s = Session(root=tmp_path, mode="auto")
    a = ProjectAgent(s, llm=ScriptedLLM([call("read_file", path="a.py"), say("ok")]))
    a.ask("look at a.py")
    r = a.activity.report()
    assert r.startswith("Finished after") and "'look at a.py'" in r and "1 reads" in r and "✓ reading a.py" in r and not a.activity.running


# ------------------------------------------------------------------ questions about the running work
def test_a_status_question_is_answered_from_the_facts_without_calling_the_model(tmp_path):
    llm = ScriptedLLM([])
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm)
    a.activity.begin("write the report")
    a.activity.apply({"type": "tool_start", "name": "run_shell", "args": {"command": "apt install texlive"}})
    a.activity.apply({"type": "tool_output", "line": "Setting up texlive-base"})
    out = a.side_answer("what are you doing?")
    assert "Now: running `apt install texlive` — latest output: Setting up texlive-base" in out and not llm.seen                  # no model call


def test_other_questions_go_to_the_model_with_the_facts_and_leave_the_conversation_alone(tmp_path):
    llm = ScriptedLLM([say("I picked pytest because the project already has tests/ with pytest fixtures.")])
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm)
    a.history = [HumanMessage(content="fix the tests")]
    a.activity.begin("fix the tests")
    before = list(a.history)
    out = a.side_answer("why did you pick pytest?")
    assert out.startswith("I picked pytest because")
    sent = "\n".join(str(m.content) for m in llm.seen[0])
    assert "FACTS about the work in progress" in sent and "fix the tests" in sent and "why did you pick pytest?" in sent and "Do not call tools" in sent
    assert a.history == before                                                                                    # the conversation was not touched


def test_when_the_model_cannot_answer_the_facts_are_given_instead(tmp_path):
    class Broken(ScriptedLLM):
        def invoke(self, messages, **kw):
            raise RuntimeError("model busy")
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=Broken([]))
    a.activity.begin("task")
    out = a.side_answer("why did you do that?")
    assert "Working for" in out and "I could not ask the model: RuntimeError" in out


# ------------------------------------------------------------------ jobs and approvals
def test_jobs_run_in_threads_keep_their_result_or_error_and_are_numbered():
    m = JobManager()
    ok = m.start("agent", "count", lambda: 42)
    boom = m.start("agent", "bad", lambda: 1 / 0)
    gate = threading.Event()
    slow = m.start("turn", "slow", lambda: gate.wait(5) and "late")
    ok.done.wait(2)
    boom.done.wait(2)
    assert (ok.n, boom.n, slow.n) == (1, 2, 3) and ok.result == 42 and ok.status() == "finished" and isinstance(boom.error, ZeroDivisionError) and boom.status() == "failed"
    assert slow.alive and slow.status() == "running" and m.running() == [slow] and m.get(2) is boom and m.get(9) is None
    assert [j.n for j in m.unannounced()] == [1, 2]                                                               # finished background agents not yet reported
    ok.announced = True
    assert [j.n for j in m.unannounced()] == [2]
    gate.set()
    slow.done.wait(2)
    assert slow.result == "late" and slow.elapsed() >= 0
    stopped = m.start("agent", "s", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    stopped.done.wait(2)
    assert stopped.status() == "stopped"                                                                          # an interrupt is "stopped", not "failed"


def test_kill_cancels_the_agent_of_a_running_job():
    m = JobManager()

    class FakeAgent:
        cancelled = False

        def cancel(self):
            self.cancelled = True
            gate.set()
    gate = threading.Event()
    agent = FakeAgent()
    job = m.start("agent", "t", lambda: gate.wait(5), agent=agent)
    assert m.kill(job.n) is True and agent.cancelled
    job.done.wait(2)
    assert m.kill(job.n) is False and m.kill(99) is False


def test_a_prompt_from_the_foreground_worker_is_asked_directly_and_counted():
    ap = Approvals()
    seen = []
    ask = ap.wrap(lambda q: seen.append(ap.asking) or "yes", "run command")
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("a", ask("ok?")))
    t.start()
    t.join(3)
    assert out["a"] == "yes" and seen == [1] and ap.asking == 0                                                   # asking > 0 WHILE the question is open


def test_a_detached_worker_waits_for_the_user_and_the_question_is_served_when_they_return():
    ap = Approvals()
    ap.detached = True
    ask = ap.wrap(lambda q: f"answered {q}", "run `apt install x`")
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("a", ask("go?")))
    t.start()
    time.sleep(0.3)
    assert t.is_alive() and ap.waiting() == "run `apt install x`" and "a" not in out                              # parked, nothing was asked of the user
    assert ap.serve() == 1
    t.join(3)
    assert out["a"] == "answered go?" and ap.waiting() is None and ap.serve() == 0


def test_stopping_a_job_wakes_a_parked_worker_with_a_refusal():
    ap = Approvals()
    ap.detached = True
    ask = ap.wrap(lambda: "never", "edit file")
    out = {}

    def worker():
        try:
            ask()
        except KeyboardInterrupt:
            out["refused"] = True
    t = threading.Thread(target=worker)
    t.start()
    time.sleep(0.2)
    ap.release_all()
    t.join(3)
    assert out.get("refused") and not t.is_alive()


# ------------------------------------------------------------------ the troupe: named jobs
def test_a_named_job_is_addressable_and_unnamed_jobs_are_not():
    m = JobManager()
    gate = threading.Event()
    fixer = m.start("agent", "fix it", lambda: gate.wait(5) and "done", name="fixer")
    plain = m.start("agent", "look around", lambda: "ok")
    plain.done.wait(2)
    assert fixer.name == "fixer" and plain.name is None
    assert m.by_name("fixer") is fixer and m.by_name("nope") is None
    assert {j.n for j in m.roster()} == {fixer.n, plain.n}
    gate.set()
    fixer.done.wait(2)


def test_a_second_live_job_with_the_same_name_is_suffixed():
    m = JobManager()
    gate = threading.Event()
    first = m.start("agent", "a", lambda: gate.wait(5), name="scout")
    second = m.start("agent", "b", lambda: "done", name="scout")
    assert first.name == "scout" and second.name == "scout-2"
    gate.set()
    first.done.wait(2)


def test_by_name_prefers_the_live_job_over_a_finished_one_with_the_same_name():
    m = JobManager()
    first = m.start("agent", "a", lambda: "done")
    first.done.wait(2)
    first.name = "scout"                                                           # simulate a finished job that once held the name
    gate = threading.Event()
    second = m.start("agent", "b", lambda: gate.wait(5), name="scout")
    assert m.by_name("scout") is second                                           # the live one, not the stale finished one
    gate.set()
    second.done.wait(2)
