"""Expanding the collapsed steps: /out (last turn, one, range, all), Ctrl+O, and the click-to-expand HTML export."""
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from atun.ui.export import to_html
from atun.ui.paste import EXPAND_KEY
from atun.ui.repl import repl
from atun.ui.transcript import Transcript
from tests.fakes import ScriptedLLM, call, say


def tr_with(n_per_turn=(2, 3)):
    t = Transcript()
    for turn, n in enumerate(n_per_turn):
        t.begin_turn()
        for i in range(n):
            t.begin("read_file", {"path": f"t{turn}f{i}.py"})
            t.finish(f"1\tcontent {turn}-{i}")
    return t


def test_select_the_last_turn_one_step_a_range_or_everything():
    t = tr_with()
    assert [s.n for s in t.select("")] == [3, 4, 5]                      # the last turn only
    assert [s.n for s in t.select("2")] == [2] and [s.n for s in t.select("2-4")] == [2, 3, 4] and [s.n for s in t.select("4-2")] == [2, 3, 4]
    assert [s.n for s in t.select("all")] == [1, 2, 3, 4, 5] and t.select("99") == [] and t.select("zzz") == []
    assert [s.n for s in Transcript().select("")] == []
    t.begin_turn()                                                         # a new turn with no steps yet: fall back to the latest step
    assert [s.n for s in t.select("")] == [5]


@pytest.fixture
def drive(monkeypatch, capsys):
    def run(root, inputs, llm=None):
        it = iter(inputs)

        def fake_input(prompt=""):
            try:
                v = next(it)
            except StopIteration:
                raise EOFError from None
            print(prompt + v)
            return v
        monkeypatch.setattr("builtins.input", fake_input)
        repl(root=root, mode="auto", llm=llm, start_model=False, confirm_dir=False)
        return capsys.readouterr().out
    return run


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    for n in ("a", "b", "c"):
        (d / f"{n}.py").write_text(f"# file {n}\nvalue_{n} = 1\n")
    return d


def by_input(out):
    """{typed input: the output that followed it}, from the transcript of a scripted session (the prompt echoes what was typed)."""
    parts = out.split("atun[auto]> ")[1:]
    return {p.split("\n", 1)[0]: (p.split("\n", 1)[1] if "\n" in p else "") for p in parts}


def test_out_and_ctrl_o_show_what_the_steps_did(drive, proj):
    llm = ScriptedLLM([call("read_file", path="a.py"), say("first"), call("read_file", path="b.py"), call("read_file", path="c.py"), say("second")])
    out = drive(proj, ["one", "two", "/out", "/out 1", "/out 2-3", "/out all", EXPAND_KEY + "half typed", "/out 77", "/exit"], llm=llm)
    seen = by_input(out)
    assert "value_b = 1" in seen["/out"] and "value_c = 1" in seen["/out"] and "value_a = 1" not in seen["/out"]       # /out = the LAST turn
    assert "value_a = 1" in seen["/out 1"] and "value_b" not in seen["/out 1"]
    assert "value_b = 1" in seen["/out 2-3"] and "value_c = 1" in seen["/out 2-3"] and "value_a" not in seen["/out 2-3"]
    assert all(f"value_{n} = 1" in seen["/out all"] for n in "abc")
    key = EXPAND_KEY + "half typed"
    assert key in seen and "value_b = 1" in seen[key] and "value_c = 1" in seen[key] and "value_a" not in seen[key]   # Ctrl+O = the last turn again
    assert "no step matches '77'" in seen["/out 77"]
    assert "Ctrl+O (or /out) expands them" in seen["two"]


def test_ctrl_o_with_no_steps_says_so(drive, proj):
    assert "no steps yet" in drive(proj, [EXPAND_KEY, "/exit"], llm=ScriptedLLM([]))


# ------------------------------------------------------------------ HTML export
def history():
    return [HumanMessage(content="[overview]\n\n---\nRequest: read <script>alert(1)</script> please"),
            AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "c1"},
                                              {"name": "run_shell", "args": {"command": "false"}, "id": "c2"}]),
            ToolMessage(content="1\tprint('<b>hi</b>')", tool_call_id="c1", name="read_file"),
            ToolMessage(content="[exit 1]\nboom", tool_call_id="c2", name="run_shell"),
            AIMessage(content="Done: **it works**\n\n| a | b |\n|---|---|\n| 1 | 2 |")]


def test_html_export_has_a_clickable_block_per_step_and_escapes_everything():
    h = to_html(history(), "My <session>", "/p")
    assert h.count("<details>") == 2 and h.count("</details>") == 2 and "expand all" in h and "collapse all" in h
    assert "read a.py" in h and "$ false" in h and 'class="ok"' in h and 'class="bad"' in h                 # a ✓ and a ✗ step
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in h and "<script>alert(1)" not in h and "&lt;b&gt;hi&lt;/b&gt;" in h
    assert "My &lt;session&gt;" in h and "<strong>it works</strong>" in h and "<table>" in h                    # the answer is rendered Markdown
    assert "Request:" not in h and "[overview]" not in h                                                      # the project overview prefix is not shown


def test_the_export_command_writes_html_or_markdown(drive, proj):
    llm = ScriptedLLM([call("read_file", path="a.py"), say("done")])
    out = drive(proj, ["read it", "/export html page.html", "/export notes.md", "/exit"], llm=llm)
    page = (proj / "page.html").read_text()
    assert "click to expand" in out or "click-to-expand" in out
    assert "<details>" in page and "read a.py" in page and "value_a = 1" in page
    assert (proj / "notes.md").read_text().startswith("# ")
