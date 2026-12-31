"""Verification by code: syntax, lint, tests, and claims are checked by the controller, not trusted from the model."""
import subprocess

import pytest
from langchain_core.messages import AIMessage

from atun.core import verify
from atun.core.agent import ProjectAgent
from atun.runtime.session import Session


def sess(root, mode="auto"):
    return Session(root=root, mode=mode)


def test_nothing_to_say_when_nothing_changed_or_it_is_off_or_plan_mode(tmp_path):
    assert verify.run(sess(tmp_path), [], [], "Here is an explanation.") is None
    assert verify.run(sess(tmp_path), [], ["a.py"], "done", mode="off") is None
    s = sess(tmp_path)
    s.plan_only = True
    (tmp_path / "a.py").write_text("x = 1\n")
    assert verify.run(s, [], ["a.py"], "done") is None


def test_a_syntax_error_is_found_by_code_and_marks_the_turn_failed(tmp_path):
    (tmp_path / "bad.py").write_text("def f(:\n    pass\n")
    rep = verify.run(sess(tmp_path), [], ["bad.py"], "I fixed it.")
    assert rep.failed and "syntax error" in rep.lines[0] and "bad.py" in rep.problems[0]
    assert [ok for ok, _ in rep.render()][0] is False


def test_a_serious_lint_finding_fails_but_style_notes_do_not(tmp_path):
    (tmp_path / "u.py").write_text("def f():\n    return missing_name\n")               # F821 undefined name
    rep = verify.run(sess(tmp_path), [], ["u.py"], "ok", mode="fast")
    assert rep.failed and any("F821" in p for p in rep.problems)
    (tmp_path / "n.py").write_text("import os\nx=1\n")                                    # unused import + spacing: notes only
    rep = verify.run(sess(tmp_path), [], ["n.py"], "ok", mode="fast")
    assert not rep.failed and rep.lines[0].startswith("✓ syntax OK in 1 changed file")


def test_tests_run_by_the_controller_in_auto_mode_pass_or_fail(tmp_path):
    (tmp_path / "m.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "test_m.py").write_text("from m import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    rep = verify.run(sess(tmp_path), [], ["m.py"], "done")
    assert not rep.failed and rep.tests_ran and rep.tests_ok and any("tests passed" in l for l in rep.lines)
    (tmp_path / "m.py").write_text("def add(a, b):\n    return a - b\n")
    rep = verify.run(sess(tmp_path), [], ["m.py"], "done")
    assert rep.failed and rep.tests_ok is False and "FAILED" in rep.lines[1] and "exits" in rep.problems[0]


def test_in_manual_mode_tests_are_not_run_unasked_and_the_report_says_so(tmp_path):
    (tmp_path / "m.py").write_text("x = 1\n")
    (tmp_path / "test_m.py").write_text("def test_x():\n    assert False\n")
    rep = verify.run(sess(tmp_path, "manual"), [], ["m.py"], "done")
    assert not rep.failed and not rep.tests_ran and any("tests not run" in l and "manual" in l for l in rep.lines)


def test_a_claim_of_passing_tests_without_evidence_is_flagged(tmp_path):
    rep = verify.run(sess(tmp_path, "manual"), [], [], "All tests pass now.")
    assert rep and any("says tests pass" in l and "no passing test run was observed" in l for l in rep.lines)
    (tmp_path / "m.py").write_text("x = 1\n")
    (tmp_path / "test_m.py").write_text("def test_x():\n    assert False\n")
    rep = verify.run(sess(tmp_path), [], ["m.py"], "Everything works and the tests are passing.")
    assert rep.failed and any("tests fail" in l for l in rep.lines)


def tool_turn(name, args, content, call_id):
    return [AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}]), type("T", (), {})]


def test_a_passing_test_run_by_the_agent_after_its_last_edit_is_reused(tmp_path):
    from langchain_core.messages import ToolMessage
    (tmp_path / "m.py").write_text("x = 1\n")
    (tmp_path / "test_m.py").write_text("def test_x():\n    assert False\n")                # would FAIL if the controller re-ran it
    msgs = [AIMessage(content="", tool_calls=[{"name": "edit_file", "args": {"path": "m.py"}, "id": "1"}]),
            ToolMessage(content="edited m.py", tool_call_id="1", name="edit_file"),
            AIMessage(content="", tool_calls=[{"name": "run_tests", "args": {}, "id": "2"}]),
            ToolMessage(content="[exit 0]\n1 passed", tool_call_id="2", name="run_tests")]
    rep = verify.run(sess(tmp_path), msgs, ["m.py"], "done")
    assert rep.tests_ok is True and "run by the agent" in rep.lines[1]
    msgs += [AIMessage(content="", tool_calls=[{"name": "edit_file", "args": {"path": "m.py"}, "id": "3"}]), ToolMessage(content="edited m.py", tool_call_id="3", name="edit_file")]
    rep = verify.run(sess(tmp_path), msgs, ["m.py"], "done")                               # an edit AFTER the passing run: it must run again
    assert rep.tests_ok is False


class Script:
    def __init__(self, replies):
        self.replies, self.seen = list(replies), []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        self.seen.append(messages[-1].content if messages else "")
        return self.replies.pop(0) if self.replies else AIMessage(content="done")


def test_the_agent_sends_findings_back_once_and_reports_the_final_state(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path)
    llm = Script([AIMessage(content="", tool_calls=[{"name": "write_file", "args": {"path": "m.py", "content": "def f(:\n"}, "id": "1"}]),
                  AIMessage(content="Written."),
                  AIMessage(content="", tool_calls=[{"name": "write_file", "args": {"path": "m.py", "content": "def f():\n    return 1\n"}, "id": "2"}]),
                  AIMessage(content="Fixed the syntax.")])
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm)
    reports = []
    out = a.ask("create m.py", verify=True, on_event=lambda m: reports.append(m))
    assert out.startswith("Written.") and out.endswith("Fixed the syntax.") and (tmp_path / "m.py").read_text() == "def f():\n    return 1\n"
    assert any("asking the model to fix them once" in m for m in reports) and any("The controller verified your changes" in str(x) for x in llm.seen)
    assert a.last_verification is not None and not a.last_verification.failed


def test_verification_is_only_for_interactive_turns_and_never_loses_the_answer(tmp_path, monkeypatch):
    llm = Script([AIMessage(content="", tool_calls=[{"name": "write_file", "args": {"path": "bad.py", "content": "def f(:\n"}, "id": "1"}]), AIMessage(content="Done.")])
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm)
    assert a.ask("make bad.py") == "Done." and a.last_verification is None            # default: no verification (skills, fix loops, evals)
    llm2 = Script([AIMessage(content="Fine.")])
    b = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm2)
    monkeypatch.setattr(verify, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert b.ask("hi", verify=True) == "Fine."                                         # a crash in verification keeps the answer


@pytest.mark.parametrize("mode", ["off", "fast", "full"])
def test_modes_are_honoured(tmp_path, mode):
    (tmp_path / "bad.py").write_text("def f(:\n")
    rep = verify.run(sess(tmp_path), [], ["bad.py"], "done", mode=mode)
    assert (rep is None) if mode == "off" else rep.failed


def test_a_fix_round_keeps_the_first_report_and_every_changed_file(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path)
    write = lambda i, path, body: AIMessage(content="", tool_calls=[{"name": "write_file", "args": {"path": path, "content": body}, "id": i}])
    llm = Script([write("1", "feature.py", "def f():\n    return 1\n"), write("2", "bad.py", "def g(:\n"),
                  AIMessage(content="I added f in feature.py and g in bad.py."),
                  write("3", "bad.py", "def g():\n    return 2\n"), AIMessage(content="Fixed the syntax of bad.py.")])
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm)
    out = a.ask("add f and g", verify=True)
    assert "I added f in feature.py" in out and "Fixed the syntax of bad.py." in out
    assert {("+", "bad.py"), ("+", "feature.py")} <= set(a.last_changes)


def test_a_piped_test_run_that_failed_does_not_count_as_passed():
    from atun.core.verify import _test_outcome
    assert _test_outcome("pytest -q | tail -5", "[exit 0]\nF                    [100%]") is False
    assert _test_outcome("pytest -q 2>&1 | tail -5", "[exit 0]\n1 failed, 10 passed in 1s") is False
    assert _test_outcome("pytest -q | tail -1", "[exit 0]\n11 passed in 1s") is True
    assert _test_outcome("pytest -q | head -1", "[exit 0]\ncollecting") is None
    assert _test_outcome("pytest -q -k 'a or b'", "[exit 0]\n") is True


def test_files_outside_the_project_are_not_checked_with_this_projects_tests(tmp_path):
    from atun.core import verify
    from atun.runtime.session import Session
    proj, other = tmp_path / "proj", tmp_path / "other"
    (proj / "tests").mkdir(parents=True)
    other.mkdir()
    (proj / "pyproject.toml").write_text("")
    (proj / "tests" / "test_x.py").write_text("def test_x():\n    assert False\n")
    (other / "app.py").write_text("x = 1\n")
    rep = verify.run(Session(root=proj, mode="auto"), [], [str(other / "app.py")], "done")
    assert not rep.failed and not rep.tests_ran


def test_a_file_changed_by_someone_else_during_the_turn_is_not_what_gets_verified(tmp_path, monkeypatch):
    from atun.core import verify
    from atun.core.agent import ProjectAgent
    from atun.runtime import guard
    from atun.runtime.session import Session
    from tests.test_claude_cache import ScriptedLLM, call, say
    seen = []
    monkeypatch.setattr(verify, "run", lambda sess, msgs, changed, *a, **k: seen.append(changed))
    monkeypatch.setattr(guard, "is_repo", lambda root: True)
    monkeypatch.setattr(guard, "state", lambda root: {})
    monkeypatch.setattr(guard, "diff_states", lambda before, after: [("~", "someone_elses.py")])
    agent = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=ScriptedLLM([call("write_file", path="mine.py", content="x = 1\n"), say("done")]))
    agent.ask("write mine.py", verify=True)
    assert seen and [p.rsplit("/", 1)[-1] for p in seen[0]] == ["mine.py"]


def test_only_files_a_command_names_count_as_written_by_it():
    from langchain_core.messages import AIMessage

    from atun.core.agent import written_by_commands
    ran = AIMessage(content="", tool_calls=[{"name": "run_shell", "args": {"command": "sed -i s/a/b/ pkg/mine.py"}, "id": "1"}])
    assert written_by_commands([ran], [("~", "pkg/mine.py"), ("~", "tests/test_other.py")]) == ["pkg/mine.py"]
    server = AIMessage(content="", tool_calls=[{"name": "run_shell", "args": {"command": "python3 -m http.server 8766"}, "id": "2"}])
    assert written_by_commands([server], [("~", "tests/test_other.py")]) == []
