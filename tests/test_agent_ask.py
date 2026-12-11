
from atun.core.agent import ProjectAgent
from atun.runtime.session import Session
from tests.fakes import ScriptedLLM, call, first_human, say, user_requests
from tests.test_toolcalls import OBSERVED


def agent_for(tmp_path, replies, **kw):
    sess = Session(root=tmp_path, mode="auto", **kw)
    return ProjectAgent(sess, llm=ScriptedLLM(replies)), sess


def test_ask_applies_a_recovered_edit_and_keeps_history(tmp_path):
    (tmp_path / "stats.py").write_text('def average(xs):\n    """Mean."""\n    return sum(xs) / (len(xs) - 1)\n')
    a, sess = agent_for(tmp_path, [say(OBSERVED), say("Handled the empty list.")])
    out = a.ask("make average handle empty lists")
    assert out == "Handled the empty list." and sess.edits
    assert a.last.recovered == 1 and a.last.stop == "done"
    assert len(a.history) == 4 and a.usage["calls"] == 2


def test_second_question_sees_the_first_turn(tmp_path):
    a, _ = agent_for(tmp_path, [say("first answer"), say("second answer")])
    a.ask("one")
    a.ask("two")
    sent_second = a._llm.seen[1]
    assert user_requests(sent_second) == ["one", "two"]


def test_system_prompt_contains_repo_map_and_instructions(tmp_path):
    (tmp_path / "ATUN.md").write_text("always use tabs")
    (tmp_path / "m.py").write_text("def add(a, b):\n    return a + b\n")
    a, _ = agent_for(tmp_path, [say("ok")])
    a.ask("hi")
    system = a._llm.seen[0][0].content
    first = first_human(a._llm.seen[0])
    assert "always use tabs" in first and "def add:1" in first and "Request: hi" in first
    assert "always use tabs" not in system and "def add" not in system and str(tmp_path) in system   # system prompt is static


def test_thinking_blocks_are_stripped_from_the_answer(tmp_path):
    a, _ = agent_for(tmp_path, [say("<think>hmm</think>The answer.")])
    assert a.ask("q") == "The answer."


def test_stopped_turns_explain_why(tmp_path):
    """A repetition that never resolves is noted and nudged, never ended on its own; the real backstop (here the step limit,
    forced low) is what finally stops the turn, with a summary attempt first."""
    (tmp_path / "a.py").write_text("x = 1\n")
    sess = Session(root=tmp_path, mode="auto")
    a = ProjectAgent(sess, max_steps=3, llm=ScriptedLLM([lambda m: call("edit_file", path="a.py", old="NOPE", new="y")] * 30))
    out = a.ask("edit")
    assert "stopped" in out and a.last.stop == "max_steps"


def test_fix_loop_insists_when_the_model_only_talks(tmp_path):
    (tmp_path / "m.py").write_text("def add(a, b):\n    return a - b\n")
    (tmp_path / "test_m.py").write_text("from m import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    a, sess = agent_for(tmp_path, [
        say("The bug is that add subtracts. I would change the minus to a plus."),      # prose, no edit
        call("edit_file", path="m.py", old="return a - b", new="return a + b"),          # after the nudge
        say("Changed the operator."),
    ])
    r = a.fix_loop("python -m pytest -q -x", max_iters=3)
    assert r["success"] and r["iterations"] == 2 and len(sess.edits) == 1


def test_delegate_runs_a_read_only_subagent_with_a_fresh_context(tmp_path):
    (tmp_path / "m.py").write_text("def add(a, b):\n    return a + b\n")
    llm = ScriptedLLM([
        call("delegate", task="where is add defined?"),         # main agent
        say("add is defined at m.py:1"),                          # sub-agent's answer (same scripted model)
        say("The function lives in m.py."),                       # main agent's final
    ])
    sess = Session(root=tmp_path, mode="auto")
    a = ProjectAgent(sess, llm=llm)
    assert "delegate" not in [t.name for t in a.tools]                  # deferred: loaded on first use
    out = a.ask("find add")
    assert out == "The function lives in m.py." and "delegate" in sess.loaded_tools
    tool_msg = next(m for m in a.history if m.type == "tool")
    assert "m.py:1" in tool_msg.content
    child_system = llm.seen[1][0].content                          # the sub-agent's first model call
    assert "PLAN MODE" in child_system
    assert "delegate" not in [t.name for t in llm.bound_tools]      # the last bind was the main agent's; children never get it


def test_fix_loop_honours_the_deadline(tmp_path):
    (tmp_path / "test_x.py").write_text("def test_x():\n    assert False\n")
    a, _ = agent_for(tmp_path, [])
    a.deadline = 1.0
    r = a.fix_loop("python -m pytest -q -x", max_iters=5)
    assert not r["success"] and r["reason"] == "time limit reached" and r["iterations"] == 0


def test_ollama_replies_are_capped_and_calls_have_a_timeout(monkeypatch):
    monkeypatch.setenv("ATUN_PROVIDER", "ollama")
    monkeypatch.setenv("ATUN_MAX_TOKENS", "777")
    monkeypatch.setenv("ATUN_LLM_TIMEOUT", "42")
    from atun.llm.factory import get_llm
    llm = get_llm("t")
    assert llm.num_predict == 777 and llm.client_kwargs["timeout"] == 42


def test_the_server_model_has_no_reply_cap_and_local_ollama_a_generous_one(monkeypatch):
    from atun.llm import factory
    monkeypatch.delenv("ATUN_MAX_TOKENS", raising=False)
    monkeypatch.setenv("ATUN_PROVIDER", "ollama")
    assert factory.get_llm("t").num_predict == 8192 and factory.reply_cap() == 8192
    monkeypatch.setenv("ATUN_PROVIDER", "atun-model")
    monkeypatch.setattr(factory, "atun_server", lambda: ("http://x", "tok"))
    assert factory.get_llm("t").num_predict == -1 and factory.reply_cap() == 0          # -1: the model writes until it is done
    monkeypatch.setenv("ATUN_MAX_TOKENS", "5000")                                       # an explicit cap still works for both
    assert factory.get_llm("t").num_predict == 5000 and factory.reply_cap() == 5000
    from atun.config import get_settings
    monkeypatch.delenv("ATUN_MAX_TOKENS", raising=False)
    assert get_settings().turn_timeout == 3600


def test_security_keywords_preload_the_scanning_tools_without_a_search(tmp_path):
    """Same pattern as browser/cloud/doc_write: a word that clearly means security scanning should make the tool callable on the first step."""
    sess = Session(root=tmp_path, mode="auto")
    a = ProjectAgent(sess, llm=ScriptedLLM([say("ok")]))
    assert "recon" not in [t.name for t in a.tools]
    a.ask("run an nmap scan against 10.0.0.5")
    assert "recon" in sess.loaded_tools

    sess2 = Session(root=tmp_path, mode="auto")
    b = ProjectAgent(sess2, llm=ScriptedLLM([say("ok")]))
    b.ask("check this repo for hardcoded secrets with gitleaks")
    assert "sast_scan" in sess2.loaded_tools and "secret_scan" in sess2.loaded_tools
