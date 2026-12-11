"""Markdown rendering in the terminal, /view, /out for a read .md file, and the expand hint after a turn."""
import re

from langchain_core.messages import AIMessage

from atun.ui.markdown import looks_like_markdown, render_markdown, strip_line_numbers

plain = lambda s: re.sub(r"\033\[[0-9;]*m", "", s)  # noqa: E731
MD = "# Title\n\nSome **bold** and `code`.\n\n- one\n- two\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```python\nprint('x')\n```\n"


def test_markdown_is_styled_on_a_terminal_and_untouched_otherwise():
    out = render_markdown(MD, color=True, width=60)
    assert "\x1b[" in out and "**" not in out and "`code`" not in out                 # markup replaced by styling
    flat = plain(out)
    assert "Title" in flat and "Some bold and code." in flat and "• one" in flat and "print('x')" in flat
    assert re.search(r"a\s+b", flat) and re.search(r"1\s+2", flat) and "|" not in flat            # the table lost its pipes
    assert render_markdown(MD, color=False) == MD and render_markdown("   ", color=True) == "   "
    assert render_markdown("plain words", color=None) == "plain words"                  # not a tty here: raw text


def test_detection_and_line_number_stripping():
    assert looks_like_markdown("## Heading") and looks_like_markdown("a **b** c") and not looks_like_markdown("just a sentence.")
    assert strip_line_numbers("1\t# Title\n2\ttext") == "# Title\ntext"


class Scripted:
    def __init__(self, path):
        self.replies = [AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": path}, "id": "1"}]),
                        AIMessage(content="It says **hello**.")]

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        return self.replies.pop(0) if self.replies else AIMessage(content="done")


def test_view_and_out_show_markdown_files_and_the_turn_ends_with_an_expand_hint(tmp_path, monkeypatch, capsys):
    (tmp_path / "NOTES.md").write_text("# Notes\n\nSome text\n")
    (tmp_path / "code.py").write_text("x = 1\n")
    monkeypatch.setattr("atun.ui.markdown.sys.stdout.isatty", lambda: False, raising=False)
    it = iter(["read NOTES.md please", "/out 1", "/view NOTES.md", "/view code.py", "/view", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    from atun.ui.repl import repl
    assert repl(root=tmp_path, mode="auto", start_model=False, confirm_dir=False, llm=Scripted("NOTES.md")) == 0
    out = capsys.readouterr().out
    assert "It says **hello**." in out                                                  # raw because stdout is not a terminal here
    assert "1 steps" in out or "1 step" in out
    assert "Ctrl+O (or /out) expands them" in out and "# Notes" in out and "   1  x = 1" in out and "/view <file>" in out
