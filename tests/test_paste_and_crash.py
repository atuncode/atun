"""Pasting, slash-command detection, file hints; plus the crash retry and the context headroom."""
import time

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from atun.config import get_settings
from atun.core.loop import AgentLoop
from atun.ui.paste import clean_paste, is_command, looks_like_unknown_command, mentioned_paths, with_file_hints


def test_paths_and_prose_are_not_commands_but_real_commands_are():
    assert is_command("/model gemma") and is_command("/exit") and is_command("/fix pytest -q")
    assert not is_command("/sbin/makepkg -l y -c n $OUTPUT/x.tgz") and not is_command("/etc/hosts is wrong") and not is_command("/")
    assert looks_like_unknown_command("/mdoel") and not looks_like_unknown_command("/sbin/makepkg -l y")
    assert not looks_like_unknown_command("/tmp")                    # exists on disk: a path, hand it to the agent


def test_clean_paste_removes_terminal_chrome():
    raw = "\x1b[32m$ pytest -q\x1b[0m   \n│ FAILED tests/a.py::t │\n│ assert 1 == 2 │\n\n\n\nnext"
    out = clean_paste(raw)
    assert out == "pytest -q\nFAILED tests/a.py::t\nassert 1 == 2\n\nnext"
    assert clean_paste("plain text  ") == "plain text" and clean_paste("2 > 1 is true") == "2 > 1 is true"


def test_file_hints_name_existing_files_only(tmp_path):
    (tmp_path / "a.py").write_text("x")
    text = f"fix {tmp_path}/a.py:12:3 and ./a.py and /no/such/file.py"
    assert mentioned_paths(text, tmp_path) == [str(tmp_path / "a.py")]
    assert "Files named above that exist" in with_file_hints(text, tmp_path) and with_file_hints("no paths here", tmp_path) == "no paths here"


class Flaky:
    def __init__(self, errors):
        self.errors, self.calls = list(errors), 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return AIMessage(content="done")


def test_a_crashed_model_server_gets_one_retry(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    llm = Flaky([RuntimeError("ResponseError: unexpected EOF (status code: -1)")])
    res = AgentLoop(llm, [], "sys", budget_tokens=10000).run([HumanMessage(content="hi")])
    assert res.final == "done" and llm.calls == 2
    llm2 = Flaky([RuntimeError("unexpected EOF")] * 3)
    res2 = AgentLoop(llm2, [], "sys", budget_tokens=10000).run([HumanMessage(content="hi")])
    assert res2.stop == "model_error" and llm2.calls == 2
    llm3 = Flaky([ValueError("bad request")])
    assert AgentLoop(llm3, [], "sys", budget_tokens=10000).run([HumanMessage(content="hi")]).stop == "model_error" and llm3.calls == 1


@pytest.mark.parametrize("provider,expect", [("ollama", True), ("gemini", False)])
def test_local_context_budget_leaves_headroom_below_the_window(monkeypatch, provider, expect):
    monkeypatch.setenv("ATUN_PROVIDER", provider)
    monkeypatch.delenv("ATUN_CONTEXT_TOKENS", raising=False)
    s = get_settings()
    assert (s.context_tokens <= s.num_ctx - s.max_tokens) is expect


def test_prompt_colour_codes_are_hidden_from_readline_so_long_lines_wrap_correctly():
    from atun.ui.paste import rl_safe
    coloured = "\n\x1b[36matun\x1b[0m[auto]> "
    safe = rl_safe(coloured)
    assert "\x01\x1b[36m\x02" in safe and "\x01\x1b[0m\x02" in safe and "[auto]> " in safe
    assert rl_safe("plain> ") == "plain> "
