"""What the real session showed: Ollama's XML tool-call error ended a turn, a refused `sudo` was retried again and again, the step limit cut a plan that was going well,
and `rm -rf .terraform` asked every time in auto mode."""
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from atun.core.loop import AgentLoop
from atun.core.loops import LoopDetector
from atun.runtime.session import Session
from atun.security.gate import authorize
from atun.security.permissions import classify, regenerable_rm
from atun.tools.registry import make_tools

XML_500 = "XML syntax error on line 118: element <parameter> closed by </function> (status code: 500)"


class Flaky:
    """A model that fails the first `failures` calls with a given error, then answers."""

    def __init__(self, failures, error=XML_500, replies=None):
        self.failures, self.error, self.seen = failures, error, []
        self.replies = list(replies or [AIMessage(content="Done: the file is written in parts.")])

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        self.seen.append([m.content for m in messages if isinstance(m, HumanMessage)])
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError(self.error)
        return self.replies.pop(0)


def run(llm, **kw):
    events = []
    loop = AgentLoop(llm, [], "sys", budget_tokens=16000, progress=events.append, **kw)
    return loop.run([HumanMessage(content="write the doc")]), events


# ------------------------------------------------------------------ 1. the model server could not parse the tool call
def test_an_xml_tool_call_error_is_retried_by_default_with_a_shorter_call_nudge_and_the_turn_finishes():
    llm = Flaky(failures=1)
    res, events = run(llm)
    assert res.stop == "done" and "written in parts" in res.final
    assert any("could not read the model's tool call (1/4)" in e.get("reason", "") for e in events if e["type"] == "retry")
    assert any("SHORTER" in c for c in llm.seen[1]) and not any("SHORTER" in c for c in llm.seen[0])
    assert not any("SHORTER" in str(m.content) for m in res.messages)                       # the nudge is for that call only, never stored in the history


def test_it_keeps_going_through_several_failures_and_gets_firmer():
    llm = Flaky(failures=3)
    res, events = run(llm)
    assert res.stop == "done" and len([e for e in events if e["type"] == "retry"]) == 3
    assert any("~60 lines" in c for c in llm.seen[1]) and any("~30 lines" in c for c in llm.seen[3])


def test_after_the_retries_it_stops_with_a_plain_explanation_and_nothing_lost(monkeypatch):
    res, _ = run(Flaky(failures=99))
    assert res.stop == "model_error" and "could not read the model's tool call" in res.final and "/continue" in res.final and "~30 lines" in res.final
    monkeypatch.setenv("ATUN_MALFORMED_RETRIES", "0")                                       # switched off: stops at once, as before
    llm = Flaky(failures=99)
    res, events = run(llm)
    assert res.stop == "model_error" and not [e for e in events if e["type"] == "retry"] and len(llm.seen) == 1


@pytest.mark.parametrize("error", ["Error parsing tool call: raw='...'", "failed to parse tool call arguments"])
def test_other_tool_call_parse_failures_are_treated_the_same(error):
    assert run(Flaky(failures=1, error=error))[0].stop == "done"


def test_a_real_failure_is_not_retried_as_if_it_were_a_formatting_slip():
    llm = Flaky(failures=1, error="401 invalid api key")
    res, events = run(llm)
    assert res.stop == "model_error" and not [e for e in events if e["type"] == "retry"] and len(llm.seen) == 1


# ------------------------------------------------------------------ 2. a command that is always refused
def test_the_refusal_of_sudo_says_what_to_do_instead(tmp_path):
    decision, reason = classify("sudo -n rm .github/workflows/deploy.yml && echo removed")
    assert decision == "deny" and "never runs sudo" in reason and "Do NOT retry" in reason and "chown" in reason
    sess = Session(root=tmp_path, mode="auto")
    msg, _ = authorize(sess, "sudo -n rm deploy.yml")
    assert msg.startswith("DENIED") and "tell the user the exact command" in msg
    sess.shutdown()


def test_the_same_refused_command_twice_is_nudged_at_once_not_after_five_tries():
    d = LoopDetector()
    denied = "DENIED: blocked by safety policy: atun never runs sudo"
    assert d.observe("run_shell", {"command": "sudo -n rm x"}, denied) is None
    assert d.observe("run_shell", {"command": "sudo -n rm x"}, denied) == "nudge" and "EVERY time" in d.message
    d2 = LoopDetector()                                                                    # ordinary repeats keep the old, patient limit
    assert [d2.observe("read_file", {"path": "a"}, "text") for _ in range(2)] == [None, None]


# ------------------------------------------------------------------ 3. a plan that is going well is not cut off
class Worker:
    """Calls a tool every step for `n` steps, then answers."""

    def __init__(self, n):
        self.n, self.calls = n, 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        self.calls += 1
        if self.calls <= self.n:
            return AIMessage(content="", tool_calls=[{"name": "search", "args": {"pattern": f"step{self.calls}"}, "id": f"c{self.calls}", "type": "tool_call"}])
        return AIMessage(content="All steps finished.")


def step_loop(tmp_path, steps, todo_open=True, **kw):
    sess = Session(root=tmp_path, mode="auto")
    events = []
    worker = Worker(steps)
    loop = AgentLoop(worker, make_tools(sess), "sys", budget_tokens=16000, max_steps=5, emit=events.append,
                     pending_work=lambda: ["next item"] if (todo_open and worker.calls <= worker.n) else [], todo_all=True, **kw)      # the item closes when the work is done
    return loop.run([HumanMessage(content="do the plan")]), events


def test_a_turn_with_open_todo_items_gets_more_steps_instead_of_a_dead_end(tmp_path):
    res, events = step_loop(tmp_path, steps=12)
    assert res.stop == "done" and res.final == "All steps finished." and res.steps == 13
    assert any("20 more steps" in e and "1 extension(s) left" in e for e in events)


def test_the_extension_is_capped_and_can_be_switched_off(tmp_path, monkeypatch):
    res, _ = step_loop(tmp_path, steps=500)
    assert res.stop == "max_steps" and res.steps <= 5 + 20 * 2 + 1                         # two extensions, then the usual summary and stop
    monkeypatch.setenv("ATUN_STEP_EXTENSIONS", "0")
    res, events = step_loop(tmp_path, steps=12)
    assert res.stop in ("max_steps", "done") and not any("more steps" in e for e in events) and res.steps <= 7


def test_without_open_todo_items_the_old_limit_applies(tmp_path):
    res, events = step_loop(tmp_path, steps=12, todo_open=False)
    assert not any("more steps" in e for e in events) and res.steps <= 7


def test_a_turn_that_keeps_failing_is_not_extended(tmp_path):
    sess = Session(root=tmp_path, mode="auto")
    events = []

    class Failing(Worker):
        def invoke(self, messages, **kw):
            self.calls += 1
            return AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": f"missing{self.calls}.txt"}, "id": f"c{self.calls}", "type": "tool_call"}])
    loop = AgentLoop(Failing(0), make_tools(sess), "sys", budget_tokens=16000, max_steps=6, emit=events.append, pending_work=lambda: ["x"], todo_all=True)
    res = loop.run([HumanMessage(content="go")])
    assert not any("more steps" in e for e in events) and res.steps <= 8
    sess.shutdown()


# ------------------------------------------------------------------ 4. removing a folder a tool recreates
@pytest.mark.parametrize("cmd,ok", [
    ("rm -rf .terraform", True), ("rm -rf .terraform/", True), ("rm -rf ./.mypy_cache", True), ("rm -rf infra/.terraform", True),
    ("rm -rf __pycache__ .pytest_cache .ruff_cache", True),
    ("rm -rf node_modules", False), ("rm -fr dist build", False),                                  # these can hold hand-made content: they keep asking
    ("rm -rf src", False), ("rm -rf .terraform src", False), ("rm .terraform.lock.hcl", False), ("rm -f terraform.tfstate", False), ("rm -f terraform.tfstate*", False),
    ("rm -rf ../.terraform", False), ("rm -rf /.terraform", False), ("rm -rf ~/.terraform", False), ("rm -rf $HOME/.terraform", False),
    ("rm -rf .terraform*", False), ("rm -rf *", False), ("rm -rf", False), ("rm --no-preserve-root -rf .terraform", False), ("rmdir .terraform", False),
])
def test_only_regenerable_folders_named_by_a_plain_relative_path_count(cmd, ok):
    assert regenerable_rm(cmd) is ok


def test_in_auto_mode_the_regenerable_removal_runs_but_state_and_sources_still_ask(tmp_path):
    sess = Session(root=tmp_path, mode="auto")
    assert authorize(sess, "rm -rf .terraform && ls -la | tail -3")[0] is None
    assert authorize(sess, "rm -rf .terraform; rm -rf __pycache__ .pytest_cache; echo done")[0] is None
    assert authorize(sess, "rm -rf .terraform")[0] is None
    for cmd in ("rm -f .terraform.lock.hcl terraform.tfstate*", "rm -rf src", "rm -rf build", "rm -rf node_modules", "ls -la; rm -rf notes; ls"):
        msg, _ = authorize(sess, cmd)
        assert msg and "needs approval" in msg, cmd                                         # nobody to ask here: refused, i.e. it WOULD ask
    manual = Session(root=tmp_path, mode="manual")
    assert "needs approval" in authorize(manual, "rm -rf .terraform")[0]                    # manual mode asks for everything, as before
    sess.shutdown()
    manual.shutdown()


def test_an_approval_of_rm_is_still_never_remembered_even_for_a_tool_cache(tmp_path):
    from atun.security.permissions import repeat_blocked
    assert repeat_blocked("rm -rf .terraform") is True and repeat_blocked("rm -rf build") is True


def test_a_turn_still_working_on_code_it_wrote_gets_one_more_round_without_a_todo_list(tmp_path):
    class Writer(Worker):
        def invoke(self, messages, **kw):
            self.calls += 1
            if self.calls > self.n:
                return AIMessage(content="All steps finished.")
            name, args = ("write_file", {"path": "a.py", "content": "x = 1"}) if self.calls == 1 else ("search", {"pattern": f"s{self.calls}"})
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"c{self.calls}", "type": "tool_call"}])

    def go(n):
        events = []
        loop = AgentLoop(Writer(n), make_tools(Session(root=tmp_path, mode="auto")), "sys", budget_tokens=16000, max_steps=5, emit=events.append)
        return loop.run([HumanMessage(content="fix it")]), events

    res, _ = go(12)
    assert res.stop == "done" and res.final == "All steps finished."
    res, events = go(500)
    assert res.stop == "max_steps" and res.steps <= 5 + 20 + 1 and sum("more steps" in e for e in events) == 1
