"""Collapsed, numbered tool steps with /out to expand; the whole REPL turn path (which once crashed on a missing helper)."""
from langchain_core.messages import AIMessage

from atun.ui.transcript import Transcript, header, summarize


def test_summaries_for_shell_reads_edits_and_errors():
    ok, line, ex = summarize("run_shell", "[exit 0]\nline1\nline2\n[cwd: slackbuild]")
    assert ok and line == "exit 0 · 2 lines" and not ex
    ok, line, ex = summarize("run_shell", "[exit 1]\nbuilding\nSource file x not found")
    assert not ok and line == "exit 1 · 2 lines" and ex[-1] == "Source file x not found"
    assert summarize("read_file", "1\ta\n2\tb")[1] == "2 lines"
    assert summarize("edit_file", "edited a.py\nsyntax OK")[1] == "edited a.py · syntax OK"
    assert summarize("edit_file", "REFUSED: you have not read a.py")[0] is False
    assert header("run_shell", {"command": "cd x &&   ls -la"}) == "$ cd x && ls -la" and header("read_file", {"path": "a.py"}) == "read a.py"


def test_steps_are_numbered_diffs_are_capped_and_full_output_is_kept():
    t = Transcript()
    t.begin("edit_file", {"path": "a.py"})
    shown = [t.add_diff(f"+line {i}") for i in range(20)]
    assert shown[:12] == [True] * 12 and not any(shown[12:])
    step, ok, summary, excerpt, hidden = t.finish("edited a.py")
    assert step.n == 1 and hidden == 8 and "line 19" in t.full(step)
    t.begin("run_shell", {"command": "seq 1 400"})
    big, *_ = t.finish("[exit 0]\n" + "\n".join(str(i) for i in range(400)))
    assert big.n == 2 and "151 more lines" in t.full(big) and t.get(1).n == 1 and t.get().n == 2 and t.get(9) is None
    assert t.listing()[0][:2] == (1, True) and t.stats() == {"steps": 2, "failed": 0}
    t.collapsed = False
    t.begin("edit_file", {"path": "b.py"})
    assert all(t.add_diff(f"+{i}") for i in range(30))                   # expanded: nothing hidden


class Scripted:
    def __init__(self):
        self.replies = [AIMessage(content="", tool_calls=[{"name": "run_shell", "args": {"command": "echo hello-world"}, "id": "1"}]),
                        AIMessage(content="All done.")]

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        return self.replies.pop(0) if self.replies else AIMessage(content="done")


def test_repl_turn_shows_collapsed_steps_and_out_expands_them(tmp_path, monkeypatch, capsys):
    it = iter(["run echo please", "/steps", "/out 1", "/verbose", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    from atun.ui.repl import repl
    assert repl(root=tmp_path, mode="auto", start_model=False, confirm_dir=False, llm=Scripted()) == 0
    out = capsys.readouterr().out
    assert "All done." in out and "[1] $ echo hello-world" in out and "exit 0 · 1 line" in out
    assert "[1] ✓ $ echo hello-world" in out                     # /steps
    assert "hello-world\n" in out.split("/out", 1)[-1] or out.count("hello-world") >= 3     # /out 1 printed the full output
    assert "tool output: expanded" in out
