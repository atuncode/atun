"""The model is told what the project really uses (installed versions, current style) and the linters look for outdated code."""
import json

from atun.code import diagnostics as D
from atun.code.stack import stack_note


def test_a_js_project_gets_installed_versions_docs_and_the_style_card(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"next": "^15.0.0", "react": "^19.0.0"}, "devDependencies": {"typescript": "~5.4.0"}}))
    (tmp_path / "node_modules" / "next" / "dist" / "docs").mkdir(parents=True)
    (tmp_path / "node_modules" / "next" / "package.json").write_text(json.dumps({"version": "16.0.1"}))
    note = stack_note(tmp_path)
    assert "next 16.0.1" in note and "react 19.0.0" in note and "typescript 5.4.0" in note       # what is installed wins over the range
    assert "node_modules/next/dist/docs" in note and "ES modules" in note and "Server Components" in note


def test_only_the_languages_that_are_there_add_text(tmp_path):
    assert stack_note(tmp_path) == ""
    (tmp_path / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.11"\n')
    note = stack_note(tmp_path)
    assert "requires-python >=3.11" in note and "pathlib" in note and "ES modules" not in note and "RAII" not in note
    (tmp_path / "main.cpp").write_text("int main(){}")
    (tmp_path / "tool.pl").write_text("print 1;")
    note = stack_note(tmp_path)
    assert "RAII" in note and "use v5.36" in note


def test_broken_package_json_does_not_break_anything(tmp_path):
    (tmp_path / "package.json").write_text("{not json")
    assert stack_note(tmp_path) == ""


def test_ruff_gets_the_modern_rules_only_when_the_project_has_no_settings_of_its_own(tmp_path):
    tool = D.DIAG[".py"][0]
    argv = D._argv(tmp_path, tool, "a.py")
    if argv is None:
        return                                                          # ruff not installed here
    assert D.RUFF_MODERN in argv
    (tmp_path / "ruff.toml").write_text("line-length = 100\n")
    assert D.RUFF_MODERN not in D._argv(tmp_path, tool, "a.py")


def test_outdated_python_is_reported_by_the_modern_rules(tmp_path):
    import shutil
    if not shutil.which("ruff") and not (D.locate(tmp_path, "ruff")):
        return
    (tmp_path / "a.py").write_text("import os\nfrom typing import Optional\n\n\ndef f(p: Optional[str]) -> str:\n    return os.path.join('a', p or '')\n")
    report, ran = D.diagnose(tmp_path, "a.py", fast=True)
    assert "ruff" in ran and ("UP045" in report or "UP007" in report or "PTH118" in report)


def test_project_clang_tidy_and_perlcritic_settings_win(tmp_path):
    tidy = next(t for t in D.DIAG[".cpp"] if t.name == "clang-tidy")
    assert D._gated(tmp_path, tidy)
    (tmp_path / ".clang-tidy").write_text("Checks: '-*'\n")
    assert not D._gated(tmp_path, tidy)
    critic = next(t for t in D.DIAG[".pl"] if t.name == "perlcritic")
    assert D._gated(tmp_path, critic)
    (tmp_path / ".perlcriticrc").write_text("severity = 5\n")
    assert not D._gated(tmp_path, critic)


def test_the_slow_c_tools_are_left_for_the_end_of_the_turn(tmp_path):
    assert next(t for t in D.DIAG[".c"] if t.name == "clang-tidy").slow
    assert not next(t for t in D.DIAG[".c"] if t.name == "gcc").slow


def test_style_findings_reach_the_model_only_for_the_lines_it_wrote(tmp_path):
    import shutil

    from atun.code.diagnostics import locate
    from atun.core import verify
    from atun.runtime.session import Session
    if not (locate(tmp_path, "ruff") or shutil.which("ruff")):
        return
    old = "import os\n\n\ndef old(p):\n    return os.path.join('a', p)\n"                 # old code the agent did not touch: not its business
    f = tmp_path / "m.py"
    f.write_text(old + "\n\ndef new(p: 'str'):\n    return os.path.join('b', p)\n")
    s = Session(root=tmp_path, mode="auto")
    s.edits.append(("m.py", old))
    rep = verify.run(s, [], ["m.py"], "done", mode="fast", edits_since=0)
    assert rep is not None and rep.style
    assert all(":9:" in x or ":8:" in x or ":7:" in x for x in rep.style if "PTH" in x), rep.style      # only the new function's lines
    assert not any(":5:" in x for x in rep.style)


def test_layout_nits_are_never_sent_back():
    assert verify_format_only("a.py:3:1: E501 Line too long") and verify_format_only("a.py:1:1: I001 Import block is un-sorted")
    assert not verify_format_only("a.py:3:1: UP045 Use X | None")


def verify_format_only(line):
    from atun.core.verify import FORMAT_ONLY
    return bool(FORMAT_ONLY.search(line))


def test_a_new_file_is_checked_whole(tmp_path):
    import shutil

    from atun.code.diagnostics import locate
    from atun.core import verify
    from atun.runtime.session import Session
    if not (locate(tmp_path, "ruff") or shutil.which("ruff")):
        return
    (tmp_path / "n.py").write_text("import os\nx = os.path.join('a', 'b')\n")
    s = Session(root=tmp_path, mode="auto")
    s.edits.append(("n.py", None))
    rep = verify.run(s, [], ["n.py"], "done", mode="fast", edits_since=0)
    assert rep is not None and any("PTH118" in x for x in rep.style)
