"""The model server only reuses its cache for an IDENTICAL prompt prefix. Measured on this machine: a cache miss costs
~20 s (prompt processing is ~107 tokens/s on the iGPU), a hit ~0.1 s. These tests keep the prefix stable and small."""
import json

from langchain_core.utils.function_calling import convert_to_openai_tool

from atun.core.agent import ProjectAgent
from atun.runtime.session import Session
from tests.fakes import ScriptedLLM, call, say


def sig(m):
    return (m.type, m.content if isinstance(m.content, str) else str(m.content),
            json.dumps(getattr(m, "tool_calls", None) or [], sort_keys=True, default=str))


def is_prefix(shorter, longer):
    return len(longer) >= len(shorter) and [sig(m) for m in shorter] == [sig(m) for m in longer[:len(shorter)]]


def agent_for(tmp_path, replies):
    sess = Session(root=tmp_path, mode="auto")
    return ProjectAgent(sess, llm=ScriptedLLM(replies)), sess


def test_every_model_call_extends_the_previous_one_even_across_edits(tmp_path):
    (tmp_path / "stats.py").write_text("def average(xs):\n    return sum(xs) / len(xs)\n")
    a, sess = agent_for(tmp_path, [
        call("read_file", path="stats.py"), say("it averages"),                                   # turn 1
        call("edit_file", path="stats.py", old="len(xs)", new="max(len(xs), 1)"), say("changed"),  # turn 2 edits the file
        call("read_file", path="stats.py"), say("confirmed"),                                      # turn 3 reads it again
    ])
    for text in ("what does stats.py do?", "make it safe for empty lists", "read it again"):
        a.ask(text)
    seen = a._llm.seen
    assert len(seen) == 6
    for earlier, later in zip(seen, seen[1:], strict=False):
        assert is_prefix(earlier, later), "a later request no longer starts with the earlier one: the server cache is lost"


def test_system_prompt_and_tool_schemas_never_change_between_turns(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    a, _ = agent_for(tmp_path, [call("write_file", path="b.py", content="y = 1\n"), say("one"), say("two")])
    a.ask("create b.py")
    schemas_1 = json.dumps([convert_to_openai_tool(t) for t in a.tools], sort_keys=True)
    a.ask("anything else?")
    schemas_2 = json.dumps([convert_to_openai_tool(t) for t in a.tools], sort_keys=True)
    assert len({m[0].content for m in a._llm.seen}) == 1                 # one single system prompt for every call
    assert schemas_1 == schemas_2


def test_project_overview_is_sent_once_in_the_first_message(tmp_path):
    (tmp_path / "ATUN.md").write_text("always use tabs")
    a, _ = agent_for(tmp_path, [say("a"), say("b")])
    a.ask("first")
    a.ask("second")
    humans = [m.content for m in a._llm.seen[1] if m.type == "human"]
    assert "always use tabs" in humans[0] and humans[1] == "second"


def test_overview_is_sent_again_after_compaction_and_after_rewind_to_the_start(tmp_path):
    (tmp_path / "ATUN.md").write_text("always use tabs")
    a, _ = agent_for(tmp_path, [say("a"), say("SUMMARY"), say("b")])
    a.ask("first")
    a.compact()
    a.ask("after compaction")
    last_humans = [m.content for m in a._llm.seen[-1] if m.type == "human"]
    assert any("always use tabs" in h for h in last_humans[1:])           # the new message carries it again
    b, _ = agent_for(tmp_path, [say("a"), say("b")])
    b.ask("one")
    b.rewind(1)
    b.ask("two")
    assert "always use tabs" in [m.content for m in b._llm.seen[-1] if m.type == "human"][0]


def test_fixed_prompt_budget(tmp_path):
    """System prompt + tool descriptions are re-read on every cold start; keep them small (was ~3,000 tokens)."""
    a, _ = agent_for(tmp_path, [])
    chars = len(a.system) + sum(len(json.dumps(convert_to_openai_tool(t))) for t in a.tools)
    assert chars / 3.5 < 3950, f"fixed prompt grew to ~{chars / 3.5:.0f} tokens (2,077 before run_code, ~3,050 with kb/remember, ~3,600 with web/git, ~4,000 with the scope and honesty rules, ~4,600 with documents/sql/deps (34 tools), ~5,600 with every tool loaded; ~3,650 now that only a core is offered (3,830 with the chat-first rule; ~3,920 with the skill_create entry) and the rest load on request; this guards ACCIDENTAL growth, capability comes first)"


def test_warm_preprocesses_the_prefix_without_touching_the_conversation(tmp_path):
    a, sess = agent_for(tmp_path, [say("OK")])
    a.warm()
    sent = a._llm.seen[0]
    assert sent[0].type == "system" and sent[0].content == a.system and sent[1].content == "Reply with OK."
    assert a.history == [] and a.checkpoints == [] and a.usage["calls"] == 0
    assert [t.name for t in a._llm.bound_tools] == [t.name for t in a.tools]     # same tools => same cached prefix
