"""What the model and the user are told when a tool call goes wrong: exact parameter names, and a script prompt that shows the script."""
import pytest

from atun.core.loop import AgentLoop  # noqa: F401  (the loop is what turns these errors into text)
from atun.runtime.session import Session
from atun.tools.common import arg_error
from atun.tools.registry import make_tools


@pytest.fixture
def tools(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    return s, {t.name: t for t in make_tools(s)}


def fail(tool, args):
    try:
        tool.invoke(args)
    except Exception as e:                                  # noqa: BLE001
        return arg_error(tool, args, e)
    return None


def test_wrong_parameter_names_get_the_exact_signature_back(tools):
    _, t = tools
    msg = fail(t["doc_write"], {"filename": "report.docx", "content": "# hi"})
    assert msg.startswith("error: wrong arguments for doc_write: path: missing (required).")
    assert "Not parameters of this tool: filename." in msg
    assert "doc_write takes: path (required), content, overwrite, theme, source, template." in msg and "exactly those names" in msg
    msg = fail(t["diagram"], {"kind": "imports", "source": "atun"})
    assert "Not parameters of this tool: source." in msg and "path (required)" in msg and "spec" in msg                 # the diagram call from the real session


def test_other_errors_are_not_mistaken_for_argument_errors(tools):
    _, t = tools
    assert fail(t["read_file"], {"path": "nope.txt"}) is None                                                       # a normal tool answer, not an exception
    assert arg_error(t["read_file"], {}, ValueError("boom")) == ""


def test_the_script_prompt_says_what_the_script_is_not_that_the_wrapper_has_shell_operators(tools, tmp_path):
    s, t = tools
    s.mode = "auto-edit"                                    # scripts ask in this mode
    asked = []
    s.confirm = lambda cmd, why: (asked.append((cmd, why)), False)[1]
    out = t["run_code"].invoke({"language": "python", "code": "import os\n" + "\n".join(f"x{i} = {i}" for i in range(70)) + "\nprint('hi')\n"})
    assert "USER DECLINED" in out
    cmd, why = asked[0]
    assert "shell operators" not in why and "runs a python script the model wrote" in why and "from your project folder" in why
    assert "| import os" in why and "| x0 = 0" in why and "more lines not shown" in why                          # first lines shown, long scripts cut AND the person is told how much is hidden
    assert "x69" not in why and "x38 = 38" in why


def test_the_agent_loop_hands_the_model_the_exact_parameters_after_a_bad_call(tmp_path):
    from atun.core.agent import ProjectAgent
    from tests.fakes import ScriptedLLM, call, say
    s = Session(root=tmp_path, mode="auto")
    a = ProjectAgent(s, llm=ScriptedLLM([call("doc_write", filename="a.docx", content="# x"), call("doc_write", path="a.md", content="# x"), say("done")]))
    a.ask("write a document")
    results = [m.content for m in a.history if m.type == "tool"]
    assert "doc_write takes: path (required)" in results[0] and "Not parameters of this tool: filename" in results[0]
    assert results[1].startswith(("created", "wrote")) or "a.md" in results[1]                       # the corrected call went through
    assert (tmp_path / "a.md").exists()


def test_a_refused_overwrite_tells_the_model_how_to_regenerate_its_own_file_and_never_touches_the_users(tools, tmp_path):
    s, t = tools
    (tmp_path / "users.docx").write_bytes(b"the user's own file")
    out = t["doc_write"].invoke({"path": "users.docx", "content": "# new"})
    assert "REFUSED" in out and "not something you made in this session" in out and (tmp_path / "users.docx").read_bytes() == b"the user's own file"
    assert "created" in t["doc_write"].invoke({"path": "mine.md", "content": "# v1"})
    again = t["doc_write"].invoke({"path": "mine.md", "content": "# v2"})
    assert "REFUSED" in again and "you made it earlier in this session" in again and "overwrite=true" in again          # still refused, but now it says how
    assert (tmp_path / "mine.md").read_text().startswith("# v1")
    assert "created" in t["doc_write"].invoke({"path": "mine.md", "content": "# v2", "overwrite": True})
    assert (tmp_path / "mine.md").read_text().startswith("# v2")
