import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from atun.core.loop import AgentLoop
from atun.llm.claude_cache import MARK, for_claude
from tests.fakes import ScriptedLLM, call, say

HISTORY = [SystemMessage(content="rules"), HumanMessage(content="do it"),
           AIMessage(content=[{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "reading"}],
                     tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "t1", "type": "tool_call"}]),
           ToolMessage(content="body", tool_call_id="t1", name="read_file")]


def payload(messages):
    return ChatAnthropic(model="claude-sonnet-5-5", api_key="not-a-key")._get_request_payload(messages)


def test_the_request_marks_the_system_prompt_and_the_last_kept_message():
    sent = payload(for_claude(HISTORY) + [HumanMessage(content="[reminder] task list")])
    assert sent["system"][-1]["cache_control"] == MARK
    blocks = sent["messages"][-1]["content"]                     # tool result and reminder travel in one user turn
    assert [b["type"] for b in blocks] == ["tool_result", "text"]
    assert blocks[0]["cache_control"] == MARK and "cache_control" not in blocks[1]
    assert str(sent).count("cache_control") == 2


def test_thinking_is_not_replayed_and_the_history_is_not_changed():
    sent = payload(for_claude(HISTORY))
    assert "thinking" not in str(sent) and "reading" in str(sent)
    assert HISTORY[0].content == "rules" and HISTORY[3].content == "body" and len(HISTORY[2].content) == 2


def test_the_loop_marks_before_it_adds_temporary_reminders():
    llm = ScriptedLLM([say("done")])
    AgentLoop(llm, [], "rules", budget_tokens=10000, wire=for_claude, todo_text=lambda: "[ ] one").run([HumanMessage(content="hi")])
    sent = llm.seen[0]
    assert sent[1].content[-1]["cache_control"] == MARK and isinstance(sent[-1].content, str)


def test_a_short_note_after_a_nudge_does_not_replace_the_report():
    report = "Report: " + "I changed several files and ran the tests. " * 12
    llm = ScriptedLLM([call("nothing"), say(report), say("All the items on the list are now marked as done, nothing else remains to be carried out here.")])
    opened = [["item"], []]
    loop = AgentLoop(llm, [], "rules", budget_tokens=10000, pending_work=lambda: opened.pop(0) if opened else [], todo_all=True)
    out = loop.run([HumanMessage(content="go")]).final
    assert report.strip() in out and "marked as done" in out


@pytest.mark.parametrize("ending", ["On your go I will finish option A and report the result.", "If you want, I'll write it next.",
                                    "Tell me which one and I will start."])
def test_a_proposal_that_waits_for_the_user_is_not_told_to_do_it(ending):
    llm = ScriptedLLM([call("nothing"), say("Here is the proposal, in three options. " * 4 + ending)])
    res = AgentLoop(llm, [], "rules", budget_tokens=10000).run([HumanMessage(content="just propose")])
    assert res.stop == "done" and len(llm.seen) == 2
