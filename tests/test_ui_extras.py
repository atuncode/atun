"""Tab completion, /notes, /tools, /export."""
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from atun.ui.export import to_markdown
from atun.ui.paste import complete


def all_completions(text, buffer):
    out, i = [], 0
    while (c := complete(text, i, buffer)) is not None:
        out.append(c)
        i += 1
    return out


def test_slash_commands_and_paths_complete(tmp_path, monkeypatch):
    assert all_completions("/mo", "/mo") == ["/mode", "/model"]
    assert "/restore" in all_completions("/", "/") and "/q" not in all_completions("/", "/")
    (tmp_path / "src").mkdir()
    (tmp_path / "setup.py").write_text("")
    monkeypatch.chdir(tmp_path)
    assert all_completions("s", "fix s") == ["setup.py", "src/"]                       # not at the start: files, folders get a slash
    assert "/mode" not in all_completions("/mo", "look at /mo")                        # mid-sentence it is a path, not a command


def test_export_is_a_readable_transcript():
    hist = [HumanMessage(content="overview...\n---\nRequest: fix the bug"),
            AIMessage(content="", tool_calls=[{"name": "run_tests", "args": {"command": "pytest"}, "id": "1"}]),
            ToolMessage(content="[exit 1]\nFAILED a", tool_call_id="1", name="run_tests"),
            AIMessage(content="<think>hmm</think>Fixed it.")]
    md = to_markdown(hist, "demo", "/proj")
    assert "# demo" in md and "## You\nfix the bug" in md and "**run_tests**(command='pytest')" in md
    assert "FAILED a" in md and "## atun\nFixed it." in md and "hmm" not in md and "overview" not in md


def test_notes_tools_and_export_commands(tmp_path, monkeypatch, capsys):
    from atun.ui.repl import repl
    out_file = tmp_path / "chat.md"
    it = iter(["/notes", "/notes add run tests with make test", "/notes", "/notes forget 1", "/tools", f"/export {out_file}", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    assert repl(root=tmp_path, mode="manual", start_model=False, confirm_dir=False, llm=object()) == 0
    out = capsys.readouterr().out
    assert "no notes yet" in out and "saved as note 1" in out and "[1] run tests with make test" in out and "forgotten" in out
    assert "doc_write" in out and "kb" in out and "exported to" in out and out_file.exists()
