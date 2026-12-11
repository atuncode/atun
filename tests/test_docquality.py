"""What makes a generated document trustworthy: a cover without being asked, markup mistakes reported back, outputs that are out of date
caught at the end of the turn, and answers that claim files that do not exist."""
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from atun.core import verify
from atun.core.agent import ProjectAgent
from atun.core.context import OLD_RESULT, ContextGuard
from atun.runtime.session import Session
from atun.tools.registry import make_tools
from atun.tools.richdoc import lint, parse, to_html
from tests.fakes import ScriptedLLM, say


def tools_of(sess):
    return {t.name: t for t in make_tools(sess)}


# ------------------------------------------------------------------ a cover and contents by default
def test_the_first_heading_becomes_the_cover_title_and_is_not_printed_twice(tmp_path):
    d = parse("# Atun Architecture\n\nIntro text.\n\n## One\n\ntext\n")
    assert d.meta["title"] == "Atun Architecture" and d.meta["date"] and "toc" not in d.meta
    assert all("# Atun Architecture" not in n.text for n in d.body)
    h = to_html("# Atun Architecture\n\nIntro text.\n", tmp_path, tmp_path)
    assert 'class="cover"' in h and "<h1>Atun Architecture</h1>" in h                                         # the cover carries the title
    assert "<h1" not in h.split('class="page"', 1)[1]                                                       # ...and the body does not repeat it


def test_cover_rules_and_the_automatic_contents():
    assert "title" not in parse("Just a paragraph first.\n\n# Later heading\n").meta                        # does not open with a heading: nothing invented
    assert parse("---\ncover: false\n---\n# Hi\n").meta.get("title") is None
    assert parse("---\ntitle: Mine\n---\n# Other heading\n").meta["title"] == "Mine"
    assert "title" not in parse("```\n# not a title, a code comment\n```\n\ntext").meta
    many = "# T\n\n" + "\n\n".join(f"## S{i}\n\ntext" for i in range(5))
    assert parse(many).meta["toc"] is True and "toc" not in parse("# T\n\n## A\n\n## B\n").meta
    assert parse("---\ntoc: false\n---\n" + many).meta["toc"] is False


# ------------------------------------------------------------------ markup mistakes are reported, not swallowed
def test_lint_names_each_kind_of_mistake(tmp_path):
    (tmp_path / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\nx")
    bad = ('::: card icon=tools color=mauve title="A"\ntext\n:::\n\n::: card icon=sparkles title="B"\ntext\n\n![fine](ok.png)\n![gone](nope.png)\n'
           '::: sparkle\nx\n:::\n:::\n:::\n:::\n```\n::: not a block inside code\n```\n')
    w = lint(bad, tmp_path, tmp_path)
    joined = " | ".join(w)
    assert "unknown icon" in joined and "'brain'" not in joined and "'tools'" not in joined and "'sparkles'" in joined and "rocket" in joined    # tools/brain are known aliases
    assert "unknown colour" in joined and "mauve" in joined and "unknown block '::: sparkle'" in joined
    assert "nope.png" in joined and "ok.png" not in joined and "NOT embedded" in joined
    assert "stray ':::'" in joined
    unclosed = lint('::: grid cols=2\n::: card title="X"\ntext\n:::\n', tmp_path, tmp_path)
    assert unclosed and "never closed" in unclosed[0] and "'grid'" in unclosed[0]
    assert lint("# Title\n\n::: card icon=rocket color=blue title=\"A\"\ntext 🙂\n:::\n\n![](https://x.org/a.png)\n", tmp_path, tmp_path) == []


def test_doc_write_reports_the_warnings_and_stays_quiet_when_clean(tmp_path):
    t = tools_of(Session(root=tmp_path, mode="auto"))
    out = t["doc_write"].invoke({"path": "a.html", "content": "# T\n\n::: card icon=sparkles title=\"X\"\nhi\n:::\n\n![d](missing.png)\n"})
    assert out.startswith("created a.html") and "WARNINGS" in out and "'sparkles'" in out and "missing.png" in out and "overwrite=true" in out
    clean = t["doc_write"].invoke({"path": "b.html", "content": "# T\n\n::: card icon=rocket title=\"X\"\nhi\n:::\n"})
    assert "WARNINGS" not in clean


# ------------------------------------------------------------------ out-of-date outputs and false claims are caught at the end of the turn
def test_an_output_is_out_of_date_when_its_source_changes_and_current_after_regenerating(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    t = tools_of(s)
    (tmp_path / "rep.md").write_text("# Report\n\nv1\n")
    t["doc_write"].invoke({"path": "rep.docx", "source": "rep.md"})
    assert s.stale_documents() == [] and "OUT OF DATE" not in s.artifact_lines()[0]
    (tmp_path / "rep.md").write_text("# Report\n\nv2 with the corrections\n")
    assert s.stale_documents() == [("rep.docx", "rep.md")] and "OUT OF DATE" in s.artifact_lines()[0]
    t["doc_write"].invoke({"path": "rep.docx", "source": "rep.md", "overwrite": True})
    assert s.stale_documents() == [] and "OUT OF DATE" not in s.artifact_lines()[0]


def test_the_verification_step_flags_stale_documents_and_claimed_files_that_do_not_exist(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    t = tools_of(s)
    (tmp_path / "rep.md").write_text("# Report\n\nv1\n")
    t["doc_write"].invoke({"path": "rep.docx", "source": "rep.md"})
    (tmp_path / "rep.md").write_text("# Report\n\nv2\n")
    rep = verify.run(s, [], [], "I updated the document.", mode="fast")
    assert rep is not None and rep.failed and any("OUT OF DATE" in p and "rep.docx" in p and "source='rep.md'" in p for p in rep.problems)
    t["doc_write"].invoke({"path": "rep.docx", "source": "rep.md", "overwrite": True})
    assert verify.run(s, [], [], "All good.", mode="fast") is None
    rep = verify.run(s, [], [], "I created report_final.pdf and saved rep.docx.", mode="fast")
    assert rep is not None and rep.failed and any("report_final.pdf" in p and "no such file" in p for p in rep.problems) and not any("rep.docx" in p for p in rep.problems)
    assert verify.run(s, [], [], "See https://example.org/x.pdf for the spec", mode="fast") is None           # a URL is not a claim about a local file
    Path(tmp_path / "report_final.pdf").write_bytes(b"%PDF")
    assert verify.run(s, [], [], "I created report_final.pdf.", mode="fast") is None


# ------------------------------------------------------------------ context: earlier turns are lighter, the current turn is whole
def test_tool_results_from_earlier_turns_are_cut_but_the_current_turn_keeps_them():
    big = "line of a file\n" * 2000
    msgs = [HumanMessage(content="turn one"), AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "1"}]),
            ToolMessage(content=big, tool_call_id="1", name="read_file"), AIMessage(content="done one"),
            HumanMessage(content="turn two"), AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "b"}, "id": "2"}]),
            ToolMessage(content=big, tool_call_id="2", name="read_file")]
    sent = ContextGuard(budget_tokens=10**6, max_result_chars=10**6).prepare(msgs)
    assert len(sent[2].content) < OLD_RESULT + 300 and "omitted" in sent[2].content                                  # turn one's file: cut
    assert len(sent[6].content) == len(big)                                                                         # this turn's file: whole
    assert len(msgs[2].content) == len(big)                                                                         # the stored history is untouched


def test_a_stray_tool_call_tag_is_removed_from_the_answer(tmp_path):
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=ScriptedLLM([say("All done.<tool_call>")]))
    assert a.ask("hi") == "All done."


def test_natural_icon_names_resolve_to_real_icons_in_html_and_word(tmp_path):
    from atun.tools.richdoc import ICON_ALIASES, ICONS, canon, to_docx, to_html
    assert canon("tools") == "settings" and canon("Brain") == "cpu" and canon("rocket") == "rocket" and canon("🙂") == "🙂" and canon("zzz") == "zzz"
    assert all(v in ICONS for v in ICON_ALIASES.values())                                                    # every alias points at a real icon
    h = to_html('::: card icon=brain title="LLM"\nx\n:::\n', tmp_path, tmp_path)
    assert "<svg" in h and ">brain<" not in h                                                                 # drawn as an icon, not as the word
    f = tmp_path / "i.docx"
    to_docx('::: card icon=tools title="T"\nx\n:::\n', f, tmp_path, tmp_path)
    assert f.exists()
