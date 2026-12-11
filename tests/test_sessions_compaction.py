import json
import os
import stat

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from atun.core import compaction
from atun.core.agent import ProjectAgent
from atun.core.sessions import list_sessions, load_session, save_session, sessions_dir
from atun.runtime.session import Session
from tests.fakes import ScriptedLLM, call, say, user_requests


def agent_for(tmp_path, replies, persist=False, **kw):
    sess = Session(root=tmp_path, mode="auto", **kw)
    return ProjectAgent(sess, llm=ScriptedLLM(replies), persist=persist), sess


# ------------------------------------------------------------------ compaction
def test_should_compact_thresholds():
    big = [HumanMessage(content="x" * 30000)] * 6
    small = [HumanMessage(content="hi")] * 6
    assert compaction.should_compact(big, system_chars=4000, budget_tokens=16000)
    assert not compaction.should_compact(small, system_chars=4000, budget_tokens=16000)
    assert not compaction.should_compact(big[:3], 4000, 16000)                    # too short to bother


def test_transcript_shows_calls_results_and_keeps_the_tail():
    hist = [HumanMessage(content="fix it"),
            AIMessage(content="reading", tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "1", "type": "tool_call"}]),
            ToolMessage(content="x = 1", tool_call_id="1", name="read_file")]
    t = compaction.render_transcript(hist)
    assert "USER: fix it" in t and "read_file(path='a.py')" in t and "RESULT: x = 1" in t
    long = compaction.render_transcript([HumanMessage(content="q" * 1400)] * 40, limit=3000)
    assert long.startswith("...[earlier part omitted]...") and len(long) < 3100


def test_compact_replaces_history_with_the_summary(tmp_path):
    a, sess = agent_for(tmp_path, [say("first"), say("Goal: fix stats. Files changed: stats.py.")])
    a.ask("make it work")
    sess.edits.append(("stats.py", "old"))
    summary = a.compact("the stats module")
    assert summary.startswith("Goal: fix stats")
    assert [m.type for m in a.history] == ["human", "ai"] and a.history[0].content.startswith(compaction.SUMMARY_HEADER)
    prompt = a._llm.seen[-1][1].content
    assert "stats.py" in prompt and "the stats module" in prompt and "make it work" in prompt


def test_auto_compaction_triggers_in_ask_when_history_is_large(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_CONTEXT_TOKENS", "2000")
    a, _ = agent_for(tmp_path, [say("SUMMARY of earlier work"), say("answer after compaction")])
    a.history = [HumanMessage(content="old question " * 400), AIMessage(content="old answer " * 400)] * 3
    events = []
    out = a.ask("next question", on_event=events.append)
    assert out == "answer after compaction" and any("compacting" in e for e in events)
    sent = a._llm.seen[-1]                                                       # the model saw the summary, not 6 old turns
    assert any(compaction.SUMMARY_HEADER in str(m.content) for m in sent) and len(a.history) <= 4


def test_compact_with_nothing_to_compact(tmp_path):
    a, _ = agent_for(tmp_path, [])
    assert a.compact() == ""


# ------------------------------------------------------------------ sessions
def test_save_list_load_restore_roundtrip_preserves_tool_calls(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")

    def read_then_finish_todo(msgs):
        sess.todos[:] = [{"text": "step one", "status": "done"}]    # as if finished mid-turn, by the model's own todo_write call
        return call("read_file", path="a.py")

    a, sess = agent_for(tmp_path, [read_then_finish_todo, say("it sets x")], persist=True)
    a.ask("what does a.py do?")
    path = sessions_dir() / f"{a.session_id}.json"
    assert path.exists()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600                       # may contain code and output
    [meta] = list_sessions(tmp_path)
    assert meta.id == a.session_id and meta.turns == 1 and meta.title.startswith("what does a.py do")

    b, sess2 = agent_for(tmp_path, [say("continuing")], persist=True)
    b.resume(load_session(meta.id))
    assert b.session_id == a.session_id and sess2.todos == [{"text": "step one", "status": "done"}]
    assert [m.type for m in b.history] == ["human", "ai", "tool", "ai"]
    assert b.history[1].tool_calls[0]["name"] == "read_file"
    b.ask("and now?")                                                           # a new, unrelated question: the finished list is cleared, not echoed
    assert sess2.todos == []
    assert user_requests(b._llm.seen[0]) == ["what does a.py do?", "and now?"]
    assert len(list_sessions(tmp_path)) == 1                                    # same file continued, not a new session


def test_sessions_are_filtered_by_directory_and_newest_first(tmp_path):
    d1, d2 = tmp_path / "p1", tmp_path / "p2"
    d1.mkdir()
    d2.mkdir()
    a1, _ = agent_for(d1, [say("ok")], persist=True)
    a1.ask("first project")
    a2, _ = agent_for(d2, [say("ok")], persist=True)
    a2.ask("second project")
    assert [m.title for m in list_sessions(d1)] == ["first project"]
    assert {m.title for m in list_sessions()} == {"first project", "second project"}
    assert list_sessions()[0].title == "second project"


def test_not_persisted_by_default_and_corrupt_files_are_ignored(tmp_path):
    a, _ = agent_for(tmp_path, [say("ok")])
    a.ask("hello")
    assert not list(sessions_dir().glob("*.json")) if sessions_dir().exists() else True
    sessions_dir().mkdir(parents=True, exist_ok=True)
    (sessions_dir() / "broken.json").write_text("{not json")
    (sessions_dir() / "old.json").write_text(json.dumps({"version": 0}))
    assert list_sessions() == []
    with pytest.raises(ValueError):
        load_session("old")


def test_save_never_raises(tmp_path, monkeypatch):
    a, _ = agent_for(tmp_path, [say("ok")])
    monkeypatch.setattr("atun.core.sessions.sessions_dir", lambda: tmp_path / "file" / "x")
    (tmp_path / "file").write_text("i am a file, so mkdir fails")
    assert save_session(a) is None


# ------------------------------------------------------------------ rewind
def test_rewind_undoes_edits_and_conversation(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    a, sess = agent_for(tmp_path, [
        call("edit_file", path="a.py", old="x = 1", new="x = 2"), say("changed to 2"),
        call("write_file", path="b.py", content="y = 1\n"), say("created b"),
    ])
    a.ask("change x")
    a.ask("make b")
    assert (tmp_path / "b.py").exists() and (tmp_path / "a.py").read_text() == "x = 2\n"
    msg = a.rewind()                                                             # back to before turn 2
    assert "1 edit(s) undone" in msg and not (tmp_path / "b.py").exists()
    assert (tmp_path / "a.py").read_text() == "x = 2\n" and len(a.checkpoints) == 1
    assert user_requests(a.history) == ["change x"]
    a.rewind(1)                                                                  # back to the very start
    assert (tmp_path / "a.py").read_text() == "x = 1\n" and a.history == [] and a.checkpoints == []


def test_rewind_edge_cases(tmp_path):
    a, _ = agent_for(tmp_path, [say("ok")])
    assert a.rewind() == "nothing to rewind"
    a.ask("hi")
    assert "no such turn" in a.rewind(5) and "no such turn" in a.rewind(0)


def test_reset_clears_checkpoints(tmp_path):
    a, _ = agent_for(tmp_path, [say("ok")])
    a.ask("hi")
    a.reset()
    assert a.history == [] and a.checkpoints == []
