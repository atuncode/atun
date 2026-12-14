from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from atun.core.context import STUB, ContextGuard, cap_result, estimate_tokens, repair_tool_pairs
from atun.core.loops import LoopDetector


def ai_call(cid, name="read_file"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": {"path": "a"}, "id": cid, "type": "tool_call"}])


def tool(cid, text="ok"):
    return ToolMessage(content=text, tool_call_id=cid, name="read_file")


def valid_pairs(msgs):
    open_ids = set()
    for m in msgs:
        if isinstance(m, AIMessage):
            if open_ids:
                return False
            open_ids = {tc["id"] for tc in m.tool_calls}
        elif isinstance(m, ToolMessage):
            if m.tool_call_id not in open_ids:
                return False
            open_ids.discard(m.tool_call_id)
        elif open_ids:
            return False
    return not open_ids


def test_repair_adds_missing_results_and_drops_orphans():
    msgs = [HumanMessage(content="hi"), ai_call("a"), HumanMessage(content="next"), tool("zzz"), ai_call("b")]
    fixed = repair_tool_pairs(msgs)
    assert valid_pairs(fixed)
    assert any(isinstance(m, ToolMessage) and "interrupted" in m.content for m in fixed)
    assert not any(isinstance(m, ToolMessage) and m.tool_call_id == "zzz" for m in fixed)


def test_cap_result_keeps_head_and_tail():
    out = cap_result("H" * 500 + "M" * 20000 + "T" * 500, 2000)
    assert out.startswith("H" * 100) and out.endswith("T" * 100) and "omitted" in out and len(out) < 2300


def test_prepare_does_not_mutate_stored_history():
    msgs = [HumanMessage(content="x"), ai_call("a"), tool("a", "Z" * 50000)]
    before = [m.content for m in msgs]
    out = ContextGuard(budget_tokens=100000).prepare(msgs)
    assert [m.content for m in msgs] == before and len(out[-1].content) < 7000


def test_old_tool_results_are_stubbed_first_then_whole_turns_dropped():
    msgs = [SystemMessage(content="sys")]
    for i in range(12):
        msgs += [HumanMessage(content=f"q{i}"), ai_call(f"c{i}"), tool(f"c{i}", "R" * 5000), AIMessage(content=f"a{i}")]
    guard = ContextGuard(budget_tokens=6000)
    out = guard.prepare(msgs)
    assert estimate_tokens(out) <= 6000 * 0.8 + 200
    assert valid_pairs([m for m in out if not isinstance(m, SystemMessage)])
    assert isinstance(out[0], SystemMessage) and out[-1].content == "a11"          # newest turn survives
    assert any(m.content == STUB for m in out) or len(out) < len(msgs)


def test_loop_detector_nudges_once_then_stops():
    d = LoopDetector()
    assert [d.observe("edit_file", {"a": 1}, "error: not found") for _ in range(2)] == [None, None]
    assert d.observe("edit_file", {"a": 1}, "error: not found") == "nudge"
    assert [d.observe("edit_file", {"a": 1}, "error: x") for _ in range(2)] == [None, None]
    assert d.observe("edit_file", {"a": 1}, "error: x") == "stop"


def test_loop_detector_ignores_varied_calls_and_successes():
    d = LoopDetector()
    for i in range(20):
        assert d.observe("read_file", {"path": f"f{i}"}, "contents") is None


def test_consecutive_errors_trigger_even_with_different_arguments():
    d = LoopDetector(error_limit=4)
    verdicts = [d.observe("edit_file", {"old": str(i)}, "error: not found") for i in range(4)]
    assert verdicts[-1] == "nudge"


def test_one_long_turn_keeps_the_users_request():
    """36 tool steps for ONE request: trimming must never leave the server without a user message (Qwen: 500 'no user query found')."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

    from atun.core.context import ContextGuard
    msgs = [SystemMessage(content="sys"), HumanMessage(content="fix the frontend")]
    for i in range(40):
        msgs += [AIMessage(content="", tool_calls=[{"id": f"c{i}", "name": "read_file", "args": {"path": "a"}}]),
                 ToolMessage(content="x" * 3000, tool_call_id=f"c{i}", name="read_file")]
    out = ContextGuard(budget_tokens=3000).prepare(msgs)
    assert any(isinstance(m, HumanMessage) and "fix the frontend" in m.content for m in out)
    assert len(out) < len(msgs)
    ids = {tc["id"] for m in out if isinstance(m, AIMessage) for tc in m.tool_calls}
    assert all(m.tool_call_id in ids for m in out if isinstance(m, ToolMessage))      # no orphan results either


def test_a_request_is_restored_when_nothing_has_one():
    from langchain_core.messages import AIMessage, HumanMessage

    from atun.core.context import ensure_request, keep_request
    original = [HumanMessage(content="do it")] + [AIMessage(content=str(i)) for i in range(10)]
    assert ensure_request(original[1:], original)[0].content == "do it"
    kept = keep_request(original, 4)
    assert kept[0].content == "do it" and len(kept) == 5
    assert keep_request(original[:3], 4) == original[:3]
