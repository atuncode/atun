"""DeepSeek: the key selects the right client, the reply limit has DeepSeek's name, and thinking mode sends earlier reasoning back."""
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from atun.llm import factory
from atun.llm.deepseek import DeepSeekChat, deepseek_llm


def _history():
    call = AIMessage(content="", tool_calls=[{"name": "f", "args": {}, "id": "1"}], additional_kwargs={"reasoning_content": "because"})
    return [HumanMessage("hi"), call, ToolMessage("ok", tool_call_id="1"), AIMessage("done")]


def test_provider_alias_builds_a_deepseek_client(monkeypatch):
    monkeypatch.setenv("ATUN_PROVIDER", "ds")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-" + "a" * 32)
    monkeypatch.delenv("ATUN_MODEL", raising=False)
    monkeypatch.delenv("ATUN_THINK", raising=False)
    llm = factory.get_llm()
    assert isinstance(llm, DeepSeekChat) and llm.model_name == "deepseek-flash" and not llm.thinking
    assert factory.is_cloud_api()


def test_thinking_off_sends_no_reasoning_and_uses_max_tokens():
    payload = deepseek_llm("deepseek-flash", "k", False, 500, 0.1, 10)._get_request_payload(_history())
    assert payload["max_tokens"] == 500 and "max_completion_tokens" not in payload
    assert payload["extra_body"] == {"thinking": {"type": "disabled"}}
    assert all("reasoning_content" not in m for m in payload["messages"])


def test_thinking_on_returns_reasoning_on_every_assistant_turn():
    payload = deepseek_llm("deepseek-flash", "k", True, 500, 0.1, 10)._get_request_payload(_history())
    assert [m["reasoning_content"] for m in payload["messages"] if m["role"] == "assistant"] == ["because", ""]
    assert "temperature" not in payload


def test_reasoning_is_kept_from_replies_and_streams():
    llm = deepseek_llm("deepseek-flash", "k", True, 500, 0.1, 10)
    reply = {"model": "m", "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "x", "reasoning_content": "r"}}]}
    assert llm._create_chat_result(reply).generations[0].message.additional_kwargs["reasoning_content"] == "r"
    from langchain_core.messages import AIMessageChunk
    parts = [llm._convert_chunk_to_generation_chunk({"choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": t}}]}, AIMessageChunk, None)
             for t in ("a", "b")]
    assert (parts[0] + parts[1]).message.additional_kwargs["reasoning_content"] == "ab"


def test_content_filter_refusal_is_explained():
    from atun.core.agent import provider_error_hint
    assert "content filter" in provider_error_hint("Error code: 400 - Content Exists Risk", "deepseek", "deepseek-flash")


def test_key_setup_just_asks_for_the_key():
    from atun.llm.login import ask_for_key
    said = []

    def boom(*a):
        raise AssertionError("opened a browser")
    assert ask_for_key("deepseek", lambda p: " sk-abc ", said.append, interactive=True, opener=boom, clip=boom) == "sk-abc"
    assert "platform.deepseek.com" in said[0]

    def interrupted(prompt):
        raise KeyboardInterrupt
    assert ask_for_key("deepseek", interrupted, said.append) == ""


def test_a_remembered_local_model_name_is_never_sent_to_deepseek(monkeypatch):
    import os

    from atun.config import get_settings, save_state_values
    from atun.ui.repl import _use_remembered
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-" + "a" * 32)
    monkeypatch.setenv("ATUN_PROVIDER", "")
    monkeypatch.setenv("ATUN_MODEL", "")
    monkeypatch.delenv("ATUN_MODEL")
    save_state_values(model="atun-qwen3-coder:latest")
    assert _use_remembered({"mode": "auto", "provider": "deepseek", "model": "atun-qwen3-coder:latest"})
    assert "ATUN_MODEL" not in os.environ and get_settings().model == "deepseek-flash"


def test_history_is_left_alone_while_it_fits_so_the_prompt_cache_holds():
    from atun.core.context import ContextGuard
    call = AIMessage(content="", tool_calls=[{"name": "read_file", "args": {}, "id": "1"}])
    old = [HumanMessage("read it"), call, ToolMessage("x" * 5000, tool_call_id="1"), AIMessage("done"), HumanMessage("next")]
    assert ContextGuard(100_000, keep_prefix=True).prepare(old)[2].content == "x" * 5000
    assert len(ContextGuard(100_000).prepare(old)[2].content) < 5000                       # other providers: as before
    assert all(len(str(m.content)) < 5000 for m in ContextGuard(500, keep_prefix=True).prepare(old))   # over budget: trimmed all the same


def test_both_models_are_listed_and_think_sets_the_effort(monkeypatch):
    from atun.llm import catalog
    from atun.llm.factory import get_llm, reset_cache
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-" + "a" * 32)
    monkeypatch.setenv("ATUN_PROVIDER", "deepseek")
    monkeypatch.setenv("ATUN_MODEL", "deepseek-v4-pro")
    monkeypatch.delenv("ATUN_THINK", raising=False)
    rows = [e for e in catalog.cloud_entries() if e.provider == "deepseek"]
    assert [(e.name, e.active) for e in rows] == [("deepseek-flash", False), ("deepseek-v4-pro", True)]
    monkeypatch.setenv("ATUN_DEEPSEEK_THINK", "max")
    reset_cache()
    llm = get_llm("project")
    assert llm.thinking and llm.extra_body == {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}
    monkeypatch.setenv("ATUN_DEEPSEEK_THINK", "off")
    reset_cache()
    assert get_llm("project").extra_body == {"thinking": {"type": "disabled"}}


def test_an_unreadable_tool_call_is_reported_back_instead_of_vanishing():
    from langchain_core.messages import HumanMessage

    from atun.core.loop import AgentLoop
    from tests.fakes import ScriptedLLM, say
    broken = AIMessage(content="", invalid_tool_calls=[{"name": "read_file", "args": '{"path": ', "id": "x1", "error": "bad JSON", "type": "invalid_tool_call"}])
    llm = ScriptedLLM([broken, say("done")])
    res = AgentLoop(llm, [], "rules", budget_tokens=100000).run([HumanMessage(content="go")])
    assert res.stop == "done" and "NOT run" in llm.seen[1][-1].content and "read_file" in llm.seen[1][-1].content
    assert not any(getattr(m, "invalid_tool_calls", None) for m in llm.seen[1])


def test_passing_api_failures_are_retried_and_others_are_not():
    from langchain_core.messages import HumanMessage

    from atun.core.loop import AgentLoop
    from tests.fakes import ScriptedLLM, say

    class Failed(Exception):
        def __init__(self, status, text="x"):
            super().__init__(text)
            self.status_code = status

    def fail(error):
        def reply(messages):
            raise error
        return reply

    for error, calls, stop in ((Failed(503), 2, "done"), (Failed(401), 1, "model_error"), (Failed(429, "insufficient balance"), 1, "model_error")):
        llm = ScriptedLLM([fail(error), say("done")])
        loop = AgentLoop(llm, [], "rules", budget_tokens=100000)
        loop.retry_pause = 0.0
        assert loop.run([HumanMessage(content="go")]).stop == stop and len(llm.seen) == calls
    assert AgentLoop.is_transient(RuntimeError("peer closed connection without sending complete message body"))


def test_compaction_asks_on_top_of_the_same_prefix_and_keeps_the_last_exchange(tmp_path, monkeypatch):
    from langchain_core.messages import HumanMessage

    from atun.config import get_settings
    from atun.core.agent import ProjectAgent
    from atun.runtime.session import Session
    from tests.fakes import ScriptedLLM, say
    monkeypatch.setenv("ATUN_PROVIDER", "deepseek")
    assert get_settings().context_tokens == 1_000_000
    llm = ScriptedLLM([say("the summary")])
    agent = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm)
    agent.history = [HumanMessage(content="first"), AIMessage(content="did it"), HumanMessage(content="second"), AIMessage(content="did that")]
    assert agent.compact() == "the summary"
    sent = llm.seen[0]
    assert sent[0].content == agent.system and [m.content for m in sent[1:5]] == ["first", "did it", "second", "did that"]
    assert [m.content for m in agent.history[-2:]] == ["second", "did that"]
