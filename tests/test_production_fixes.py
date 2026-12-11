"""Fixes made for the production review: stop/steer during verification, late steers, deadline mid-stream, remote edit sessions,
polling, polite closers, single-column CSV, skill tool ownership, Python 3.14 skill tools."""
import time

from langchain_core.messages import AIMessage, HumanMessage

from atun.core.agent import ProjectAgent
from atun.core.loop import PROMISE, AgentLoop
from atun.core.loops import LoopDetector
from atun.runtime.session import Session
from atun.security.gate import authorize
from atun.tools.documents import rows_from
from tests.fakes import ScriptedLLM, say


def test_a_polite_closer_is_not_a_promise_but_a_real_promise_is():
    assert not PROMISE.search("I'll be here if you need anything.")
    assert not PROMISE.search("Let me know if you want more.")
    assert PROMISE.search("Let me rewrite the document:") and PROMISE.search("Now I will update the file.")


def test_polling_the_same_tool_is_not_a_stall_but_refusals_count_as_errors():
    d = LoopDetector()
    assert all(d.observe("bg_logs", {"id": 1}, "still starting") is None for _ in range(6))
    d = LoopDetector(error_limit=2)
    assert d.observe("doc_write", {"path": "a"}, "REFUSED: exists") is None
    assert d.observe("doc_write", {"path": "b"}, "REFUSED: exists") == "nudge"


def test_a_deadline_during_a_streamed_reply_stops_the_turn_instead_of_answering_with_half_a_reply(tmp_path):
    class Slow:
        def bind_tools(self, t):
            return self

        def stream(self, msgs):
            for _ in range(50):
                time.sleep(0.02)
                yield AIMessage(content="part ")

    loop = AgentLoop(Slow(), [], "sys", budget_tokens=8000, deadline=time.time() + 0.1)
    res = loop.run([HumanMessage(content="write a lot")])
    assert res.stop == "timeout" and "time limit" in res.final


def test_stop_and_steer_work_while_the_controller_verifies_between_turns(tmp_path):
    sess = Session(root=tmp_path, mode="auto")
    agent = ProjectAgent(sess, llm=ScriptedLLM([say("ok")]))
    assert not agent.busy and agent.steer("x") is False and agent.cancel() is False
    agent._in_ask = True                                   # what ask() sets for the whole call, verification included
    assert agent.busy and agent.steer("also use tabs") is True and agent.cancel() is True
    assert agent._late_steer == ["also use tabs"] and agent._cancelled
    agent._in_ask, agent._cancelled = False, False
    agent.ask("hello")                                      # the held words reach the model in its next request
    assert agent._late_steer == []


def test_words_left_in_the_inbox_when_a_turn_ends_reach_the_next_request(tmp_path):
    sess = Session(root=tmp_path, mode="auto")
    llm = ScriptedLLM([say("done")])
    agent = ProjectAgent(sess, llm=llm)
    orig = AgentLoop.run

    def run_then_late(self, messages):
        res = orig(self, messages)
        self.steer("one more thing")                        # arrives after the loop's last look at its inbox
        return res
    AgentLoop.run = run_then_late
    try:
        agent.ask("first")
    finally:
        AgentLoop.run = orig
    assert agent._late_steer == ["one more thing"]


def test_a_remote_edit_session_can_run_the_tests_nobody_is_there_to_approve(tmp_path):
    s = Session(root=tmp_path, plan_only=False, allow_mutating=False, mode="auto")
    assert authorize(s, "python3 -m pytest -q")[0] is None
    s.shutdown()


def test_single_column_csv_is_a_table(tmp_path):
    assert rows_from("name\nalice\nbob") == [["name"], ["alice"], ["bob"]]


def test_skill_tools_belong_to_their_skill_not_to_a_name_prefix(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_HOME", str(tmp_path / "home"))
    skills = tmp_path / "home" / "skills"
    code = 'def register(api):\n    @api.tool()\n    def ping(ctx, word: str) -> str:\n        """Echo."""\n        return word\n'
    for name in ("doc", "doc-tools"):
        d = skills / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: x\n---\nbody\n")
        (d / "skill.py").write_text(code)
    root = tmp_path / "p"
    root.mkdir()
    agent = ProjectAgent(Session(root=root, mode="auto"), llm=ScriptedLLM([]))
    us = agent.userskills
    assert us.tool_owner == {"doc_ping": "doc", "doc_tools_ping": "doc-tools"}
    us._forget("doc")
    assert [t.name for t in agent.sess.extra_tools] == ["doc_tools_ping"]
    t = next(t for t in agent.sess.extra_tools)
    assert t.invoke({"word": "hi"}) == "hi"                 # the tool built on Python 3.14 still has its typed argument
