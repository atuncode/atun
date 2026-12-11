"""Context continuity: a document asked for in one turn is still THERE (and editable) when corrections come in the next turn,
through context trimming, compaction and a saved session."""
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from atun.core import compaction
from atun.core.agent import ProjectAgent
from atun.core.context import BIG_ARG, ContextGuard, slim_call
from atun.core.sessions import load_session, restore_session, save_session
from atun.runtime.session import Session
from atun.tools.registry import make_tools
from tests.fakes import ScriptedLLM, say

DOC = "---\ntitle: Architecture\ntheme: ocean\n---\n## Overview\n\n::: card icon=code title=\"Core\"\nThe agent loop.\n:::\n"


def tools_of(sess):
    return {t.name: t for t in make_tools(sess)}


# ------------------------------------------------------------------ context trimming
def test_old_huge_call_arguments_are_elided_but_recent_ones_and_the_stored_history_are_not():
    big = "x" * (BIG_ARG + 5000)
    old = AIMessage(content="", tool_calls=[{"name": "doc_write", "args": {"path": "a.docx", "content": big}, "id": "1"}])
    msgs = [HumanMessage(content="make a doc"), old, ToolMessage(content="created", tool_call_id="1", name="doc_write")] + \
           [HumanMessage(content=f"m{i}") if i % 2 == 0 else AIMessage(content=f"a{i}") for i in range(12)]
    sent = ContextGuard(budget_tokens=10**6).prepare(msgs)
    cut = sent[1].tool_calls[0]["args"]["content"]
    assert len(cut) < 800 and "omitted" in cut and "a.docx" in cut and "read_file" in cut
    assert len(old.tool_calls[0]["args"]["content"]) == len(big)                          # the stored message is untouched
    recent = msgs[:2] + [ToolMessage(content="ok", tool_call_id="1", name="doc_write")]
    assert ContextGuard(budget_tokens=10**6).prepare(recent)[1].tool_calls[0]["args"]["content"] == big      # a short history is sent whole
    assert slim_call(AIMessage(content="", tool_calls=[{"name": "t", "args": {"a": "short"}, "id": "9"}])).tool_calls[0]["args"]["a"] == "short"


# ------------------------------------------------------------------ compaction keeps the requests and the documents
def test_user_requests_skip_the_overview_and_the_reminder_and_survive_two_compactions():
    h = [HumanMessage(content="[project overview]\nmuch text\n\n---\nRequest: write the architecture document, enterprise level"),
         AIMessage(content="done"),
         HumanMessage(content="make it better, add cards\n\n[Documents made in this session — x]\n- a.docx (...)"),
         AIMessage(content="ok")]
    assert compaction.user_requests(h) == ["write the architecture document, enterprise level", "make it better, add cards"]
    first = compaction.compacted("SUMMARY ONE", compaction.user_requests(h), ["- a.docx (designed docx document, built from a.md)"])
    body = first[0].content
    assert body.startswith(compaction.SUMMARY_HEADER) and "- 1: write the architecture document" in body and "- 2: make it better" in body
    assert "a.docx (designed docx document, built from a.md)" in body and "doc_write(path=..., source=..." in body
    again = compaction.user_requests(first + [HumanMessage(content="and a front page")])
    assert again == ["write the architecture document, enterprise level", "make it better, add cards", "and a front page"]
    assert len(compaction.user_requests([HumanMessage(content=f"r{i}") for i in range(40)])) == 40
    assert "- 27: r26" in compaction.compacted("s", [f"r{i}" for i in range(40)])[0].content                     # only the last 14 are listed, numbered right


def test_the_agent_compacts_with_the_documents_and_the_next_turn_carries_a_reminder(tmp_path, monkeypatch):
    s = Session(root=tmp_path, mode="auto")
    s.note_artifact(tmp_path / "arch.docx", "designed docx document", source=".atun/docsrc/arch.md", tool="doc_write")
    llm = ScriptedLLM([say("Goal: architecture doc.")])
    a = ProjectAgent(s, llm=llm)
    a.history = [HumanMessage(content="write the architecture document"), AIMessage(content="written")] * 3
    a.compact()
    first = a.history[0].content
    assert "Goal: architecture doc." in first and "write the architecture document" in first and "arch.docx (designed docx document, built from .atun/docsrc/arch.md)" in first
    llm2 = ScriptedLLM([say("Revised.")])
    a._llm = llm2
    a.ask("make it prettier")
    sent = "\n".join(str(m.content) for m in llm2.seen[0])
    assert "make it prettier" in sent and "Documents made in this session" in sent and "arch.docx" in sent and "do not start over" in sent


# ------------------------------------------------------------------ doc_write from a source file: corrections edit, they do not retype
def test_corrections_are_made_on_the_source_and_regenerated(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    t = tools_of(s)
    assert "created arch.docx" in t["doc_write"].invoke({"path": "arch.docx", "content": DOC})
    assert "built from .atun/docsrc/arch.md" in t["doc_write"].invoke({"path": "arch.html", "content": DOC})      # same markup: one shared source
    assert [p.name for p in (tmp_path / ".atun" / "docsrc").iterdir()] == ["arch.md"]
    src = tmp_path / ".atun" / "docsrc" / "arch.md"
    assert src.read_text() == DOC                                                                     # the markup was kept
    assert s.artifacts["arch.docx"]["source"] == ".atun/docsrc/arch.md" and s.artifact_lines()[0].startswith("- arch.docx (designed docx document, built from")
    note = t["doc_read"].invoke({"path": "arch.docx"})
    assert note.startswith("[built from .atun/docsrc/arch.md") and "source='.atun/docsrc/arch.md'" in note
    # the correction: edit the source, regenerate both outputs from it
    src.write_text(DOC + "\n## Security\n\n::: callout type=warning title=\"Risk\"\nNew section added in the revision.\n:::\n")
    t["read_file"].invoke({"path": ".atun/docsrc/arch.md"})
    out = t["doc_write"].invoke({"path": "arch.docx", "source": ".atun/docsrc/arch.md", "overwrite": True})
    assert "created arch.docx" in out and "built from .atun/docsrc/arch.md" in out
    assert "New section added in the revision." in t["doc_read"].invoke({"path": "arch.docx"})
    assert "doc" in s.artifacts["arch.docx"]["kind"]


def test_source_and_content_rules(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    t = tools_of(s)
    (tmp_path / "x.md").write_text(DOC)
    assert "either content or source" in t["doc_write"].invoke({"path": "x.docx", "content": "a", "source": "x.md"})
    assert "nothing to write" in t["doc_write"].invoke({"path": "x.docx"})
    assert "is not a file" in t["doc_write"].invoke({"path": "x.docx", "source": "missing.md"})
    out = t["doc_write"].invoke({"path": "x.docx", "source": "x.md"})
    assert "built from x.md" in out and s.artifacts["x.docx"]["source"] == "x.md" and not (tmp_path / ".atun" / "docsrc").exists()      # an existing source is not copied


def test_other_tools_register_their_files_too(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    t = tools_of(s)
    t["diagram"].invoke({"path": "flow.svg", "kind": "dot", "spec": "digraph G { a -> b }"})
    if (tmp_path / "flow.svg").exists():
        assert "flow.svg" in s.artifacts and s.artifacts["flow.svg"]["tool"] == "diagram"


# ------------------------------------------------------------------ saved sessions
def test_the_document_list_survives_a_saved_session(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    s.note_artifact(tmp_path / "arch.docx", "designed docx document", source="arch.md", tool="doc_write")
    a = ProjectAgent(s, llm=ScriptedLLM([]), persist=True)
    a.history = [HumanMessage(content="make a doc"), AIMessage(content="done")]
    save_session(a)
    b = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=ScriptedLLM([]))
    restore_session(b, load_session(a.session_id))
    assert b.sess.artifacts == {"arch.docx": {"kind": "designed docx document", "source": "arch.md", "tool": "doc_write"}}


def test_regenerating_with_retyped_content_updates_the_one_source_in_place(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    t = tools_of(s)
    t["doc_write"].invoke({"path": "arch.docx", "content": DOC})
    better = DOC + "\n## More\n\nImproved.\n"
    assert "built from .atun/docsrc/arch.md" in t["doc_write"].invoke({"path": "arch.docx", "content": better, "overwrite": True})
    assert [p.name for p in (tmp_path / ".atun" / "docsrc").iterdir()] == ["arch.md"] and (tmp_path / ".atun" / "docsrc" / "arch.md").read_text() == better
    assert list(s.artifacts) == ["arch.docx"]                                                          # still one document, newest version
