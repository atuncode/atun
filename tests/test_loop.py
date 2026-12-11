from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from atun.core.loop import AgentLoop
from atun.runtime.session import Session
from atun.tools.registry import make_tools
from tests.fakes import ScriptedLLM, call, say
from tests.test_toolcalls import OBSERVED


def make(tmp_path, replies, **kw):
    sess = Session(root=tmp_path, mode="auto")
    llm = ScriptedLLM(replies)
    events = []
    loop = AgentLoop(llm, make_tools(sess), "SYSTEM PROMPT", budget_tokens=16000, emit=events.append, **kw)
    return loop, llm, sess, events


def test_structured_call_then_final_answer(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    loop, llm, sess, ev = make(tmp_path, [call("read_file", path="a.py"), say("It sets x to 1.")])
    res = loop.run([HumanMessage(content="what does a.py do?")])
    assert res.stop == "done" and res.final == "It sets x to 1." and res.tool_calls == 1 and res.recovered == 0
    assert isinstance(res.messages[-2], ToolMessage) and "x = 1" in res.messages[-2].content
    assert not any(isinstance(m, SystemMessage) for m in res.messages)            # system prompt is not stored
    assert isinstance(llm.seen[0][0], SystemMessage) and llm.seen[0][0].content == "SYSTEM PROMPT"
    assert any("read_file" in e for e in ev)


def test_text_written_tool_call_is_executed_for_real(tmp_path):
    (tmp_path / "stats.py").write_text('def average(xs):\n    """Mean."""\n    return sum(xs) / (len(xs) - 1)\n')
    loop, llm, sess, ev = make(tmp_path, [say(OBSERVED), say("Fixed.")])
    res = loop.run([HumanMessage(content="fix average")])
    assert res.recovered == 1 and res.stop == "done"
    assert (tmp_path / "stats.py").read_text().endswith("return sum(xs) / len(xs) if xs else 0.0\n")
    assert sess.edits and "recovered" in " ".join(ev)
    ai = next(m for m in res.messages if isinstance(m, AIMessage) and m.tool_calls)       # history now holds a REAL call
    assert ai.tool_calls[0]["name"] == "replace_lines" and ai.tool_calls[0]["id"].startswith("recovered-")
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == ai.tool_calls[0]["id"] for m in res.messages)


def test_prose_answer_is_not_mistaken_for_a_call(tmp_path):
    loop, *_ = make(tmp_path, [say("You could use edit_file to change it, but I did not.")])
    res = loop.run([HumanMessage(content="hi")])
    assert res.recovered == 0 and res.tool_calls == 0 and res.stop == "done"


def test_unknown_tool_and_bad_arguments_come_back_as_text(tmp_path):
    loop, *_ = make(tmp_path, [call("no_such_tool", x=1), call("read_file", path=["not", "a", "string"]), say("ok")])
    res = loop.run([HumanMessage(content="go")])
    results = [m.content for m in res.messages if isinstance(m, ToolMessage)]
    assert "unknown tool 'no_such_tool'" in results[0] and results[1].startswith("error:") and res.stop == "done"


def test_repeating_a_failing_call_is_nudged_repeatedly_but_never_ends_the_turn_by_itself(tmp_path):
    """Repetition alone must never make the user type /continue: it is noted and nudged, and the turn goes on until a real
    resource limit (here the scripted replies simply run out, same as a model that moves on and answers)."""
    (tmp_path / "a.py").write_text("x = 1\n")
    same = lambda msgs: call("edit_file", path="a.py", old="NOPE", new="y")
    loop, llm, sess, ev = make(tmp_path, [same] * 20)
    res = loop.run([HumanMessage(content="edit")])
    assert res.stop == "done" and res.tool_calls == 20          # it ran through every scripted attempt; nothing stopped the turn early
    nudges = [m for m in res.messages if isinstance(m, HumanMessage) and "system notice" in m.content]
    assert len(nudges) >= 2                                     # caught again on a later relapse, not silenced after the first time
    assert any("continuing, not stopping" in e for e in ev)


def test_a_repetition_that_never_resolves_eventually_hits_the_tool_call_backstop(tmp_path):
    """If the model never breaks out of it, the turn is bounded by max_tool_calls (which itself asks for a summary first), not by
    loop detection ending things early."""
    (tmp_path / "a.py").write_text("x = 1\n")
    same = lambda msgs: call("edit_file", path="a.py", old="NOPE", new="y")
    loop, llm, sess, ev = make(tmp_path, [same] * 300, max_tool_calls=12)
    res = loop.run([HumanMessage(content="edit")])
    assert res.stop == "tool_budget" and res.tool_calls == 13              # the one extra call spent on the ignored summary request
    assert any("noting that and continuing" in e for e in ev)              # it was caught by loop detection along the way too


def test_step_and_tool_budgets(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    varied = [lambda m, i=i: call("read_file", path="a.py", start_line=i + 1) for i in range(30)]
    loop, *_ = make(tmp_path, list(varied), max_steps=4)
    assert loop.run([HumanMessage(content="x")]).stop == "max_steps"
    # the budget gives one last chance to summarize instead of a dead end: a model that keeps calling tools anyway still gets stopped,
    # one call past the cap (the extra call spent on the ignored summary request)
    loop, llm, *_ = make(tmp_path, list(varied), max_tool_calls=3)
    res = loop.run([HumanMessage(content="x")])
    assert res.stop == "tool_budget" and res.tool_calls == 4 and "/continue" in res.final
    assert "reached the limit of tool calls" in llm.seen[-1][-1].content


def test_max_steps_gives_one_last_chance_to_summarize_then_stops(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    varied = [lambda m, i=i: call("read_file", path="a.py", start_line=i + 1) for i in range(10)]
    loop, llm, *_ = make(tmp_path, list(varied), max_steps=3)
    res = loop.run([HumanMessage(content="x")])
    assert res.stop == "max_steps" and res.steps == 4 and "/continue" in res.final      # one extra step spent on the ignored summary request
    assert "reached the step limit" in llm.seen[-1][-1].content


def test_max_steps_gives_a_real_summary_when_the_model_cooperates(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    loop, llm, *_ = make(tmp_path, [call("read_file", path="a.py"), call("read_file", path="a.py"),
                                    say("Found x = 1, nothing else of note.")], max_steps=2)
    res = loop.run([HumanMessage(content="study the file")])
    assert res.stop == "done" and res.final == "Found x = 1, nothing else of note." and res.steps == 3


def test_tool_budget_gives_a_real_summary_when_the_model_cooperates(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    loop, llm, *_ = make(tmp_path, [call("read_file", path="a.py"), call("read_file", path="a.py"), call("read_file", path="a.py"),
                                    say("It found x = 1 and nothing else notable.")], max_tool_calls=3)
    res = loop.run([HumanMessage(content="study the file")])
    assert res.stop == "done" and res.final == "It found x = 1 and nothing else notable." and res.tool_calls == 3


def test_default_tool_call_budget_was_raised():
    import inspect

    from atun.core.loop import AgentLoop
    assert inspect.signature(AgentLoop.__init__).parameters["max_tool_calls"].default == 150


def test_usage_is_accumulated(tmp_path):
    r1 = AIMessage(content="", tool_calls=[{"name": "bg_status", "args": {}, "id": "u1", "type": "tool_call"}],
                   usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110})
    r2 = AIMessage(content="done", usage_metadata={"input_tokens": 150, "output_tokens": 5, "total_tokens": 155})
    loop, *_ = make(tmp_path, [r1, r2])
    res = loop.run([HumanMessage(content="x")])
    assert res.usage == {"input": 250, "output": 15, "calls": 2}


def test_history_sent_to_the_model_is_repaired(tmp_path):
    dangling = [HumanMessage(content="old"), AIMessage(content="", tool_calls=[
        {"name": "read_file", "args": {"path": "a"}, "id": "d1", "type": "tool_call"}]), HumanMessage(content="new")]
    loop, llm, *_ = make(tmp_path, [say("ok")])
    loop.run(dangling)
    sent = llm.seen[0]
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "d1" for m in sent)


def test_deadline_stops_the_loop_before_the_next_model_call(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    loop, llm, *_ = make(tmp_path, [call("read_file", path="a.py"), say("never reached")], deadline=1.0)   # long past
    res = loop.run([HumanMessage(content="x")])
    assert res.stop == "timeout" and res.steps == 0 and llm.seen == []


def test_a_failing_model_call_keeps_the_progress_made(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")

    class Flaky(ScriptedLLM):
        def invoke(self, messages):
            if len(self.seen) == 1:
                self.seen.append(messages)
                raise TimeoutError("server stopped answering")
            return super().invoke(messages)

    llm = Flaky([call("read_file", path="a.py")])
    sess = Session(root=tmp_path, mode="auto")
    loop = AgentLoop(llm, make_tools(sess), "SYS", budget_tokens=16000)
    res = loop.run([HumanMessage(content="x")])
    assert res.stop == "model_error" and "TimeoutError" in res.error and "server stopped answering" in res.final
    assert any(isinstance(m, ToolMessage) and "x = 1" in m.content for m in res.messages)      # earlier tool work kept
