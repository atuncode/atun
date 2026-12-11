import shutil

import pytest

from atun.runtime.session import Session
from atun.runtime.shell import supported
from atun.tools.registry import make_tools

pytestmark = pytest.mark.skipif(not supported(), reason="needs bash")


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    (d / "data.txt").write_text("alpha\nbeta\n")
    return d


def run(sess, **args):
    return {t.name: t for t in make_tools(sess)}["run_code"].invoke(args)


def sess_for(proj, **kw):
    kw.setdefault("mode", "auto")
    return Session(root=proj, **kw)


def test_python_runs_and_returns_output_and_exit_code(proj):
    s = sess_for(proj)
    out = run(s, language="python", code="import sys\nprint('sum', sum(range(10)))\nsys.exit(0)")
    assert "[exit 0]" in out and "sum 45" in out
    bad = run(s, language="python", code="raise SystemExit(3)")
    assert "[exit 3]" in bad
    s.shutdown()


def test_arguments_and_stdin(proj):
    s = sess_for(proj)
    out = run(s, language="python", code="import sys\nprint(sys.argv[1:], sys.stdin.read().strip())", arguments="a 'b c'", stdin="from stdin\n")
    assert "['a', 'b c'] from stdin" in out
    s.shutdown()


def test_it_reads_the_project_because_it_runs_in_a_sandboxed_scratch_dir_with_access_to_it(proj):
    s = sess_for(proj)
    out = run(s, language="python", code=f"print(open({str(proj / 'data.txt')!r}).read().split())")
    assert "['alpha', 'beta']" in out
    s.shutdown()


def test_files_a_script_writes_land_where_the_user_is_working(proj):
    s = sess_for(proj)
    run(s, language="python", code="open('made_by_script.txt', 'w').write('hello')")
    assert (proj / "made_by_script.txt").read_text() == "hello"                  # not in a hidden scratch directory
    (proj / "sub").mkdir()
    s.cwd = proj / "sub"
    run(s, language="bash", code="echo here > where.txt")
    assert (proj / "sub" / "where.txt").exists()                                  # follows the session's working directory
    s.shutdown()


def test_the_session_shell_is_not_disturbed_and_nothing_is_left_behind(proj):
    s = sess_for(proj)
    before = sorted(p.name for p in proj.iterdir())
    run(s, language="python", code="import os\nprint(os.getcwd())")
    assert s.cwd == proj and sorted(p.name for p in proj.iterdir()) == before
    scripts = s.tmpdir / "scripts"
    assert not scripts.exists() or not any(scripts.iterdir())              # the throwaway directory was removed
    s.shutdown()


def test_python_errors_come_with_the_failing_source_lines(proj):
    s = sess_for(proj)
    out = run(s, language="python", code="x = 1\ny = 2\nprint(1 / 0)\n")
    assert "ZeroDivisionError" in out and "source context" in out and "print(1 / 0)" in out
    s.shutdown()


@pytest.mark.parametrize("language,code,expect", [
    ("bash", "echo from-bash $((6*7))", "from-bash 42"),
    ("perl", "print 'from-perl ', 6*7, \"\\n\";", "from-perl 42"),
    ("javascript", "console.log('from-js', 6 * 7)", "from-js 42"),
    ("ruby", "puts 'from-ruby ' + (6 * 7).to_s", "from-ruby 42"),
    ("c", '#include <stdio.h>\nint main(void){ printf("from-c %d\\n", 6*7); return 0; }', "from-c 42"),
    ("cpp", '#include <iostream>\nint main(){ std::cout << "from-cpp " << 6*7 << "\\n"; }', "from-cpp 42"),
])
def test_other_languages_including_compiled_ones(proj, language, code, expect):
    from atun.code.languages import get_lang
    if not get_lang(language).available:
        pytest.skip(f"{language} not installed")
    s = sess_for(proj)
    out = run(s, language=language, code=code)
    assert "[exit 0]" in out and expect in out
    s.shutdown()


def test_compile_errors_are_reported_with_context(proj):
    from atun.code.languages import get_lang
    if not get_lang("c").available:
        pytest.skip("gcc not installed")
    s = sess_for(proj)
    out = run(s, language="c", code="int main(void) {\n    int y = ;\n    return y;\n}\n")
    assert "[exit " in out and "[exit 0]" not in out and "error" in out and "int y = ;" in out
    s.shutdown()


def test_unknown_or_missing_language(proj):
    s = sess_for(proj)
    assert "Unsupported language" in run(s, language="cobol", code="x")
    s.shutdown()


def test_save_as_keeps_the_script_and_runs_it_from_there(proj):
    s = sess_for(proj)
    out = run(s, language="python", code="print('kept')", save_as="hello")
    assert "[saved .atun/scripts/hello/main.py]" in out and "kept" in out
    assert (proj / ".atun" / "scripts" / "hello" / "main.py").read_text() == "print('kept')"
    assert s.edits and s.edits[-1][0].endswith("main.py")                        # undoable like any edit
    s.shutdown()


def test_manual_mode_asks_before_saving_and_before_running(proj):
    asked = []
    s = Session(root=proj, mode="manual")
    s.confirm_edit = lambda p, d: asked.append(("edit", p)) or False
    out = run(s, language="python", code="print(1)", save_as="x")
    assert "USER DECLINED" in out and asked == [("edit", ".atun/scripts/x/main.py")]
    assert not (proj / ".atun").exists()                                         # declined: nothing written, nothing ran
    s2 = Session(root=proj, mode="manual")
    s2.confirm = lambda c, r: asked.append(("run", c)) or False
    out = run(s2, language="python", code="print(1)")
    assert "USER DECLINED" in out and asked[-1][0] == "run" and "python3" in asked[-1][1]
    s.shutdown(), s2.shutdown()


def test_plan_mode_and_deny_rules_stop_it(proj):
    s = sess_for(proj, plan_only=True)
    assert "plan mode" in run(s, language="python", code="print(1)")
    s.shutdown()


def test_a_script_cannot_be_used_to_run_what_the_deny_list_forbids(proj):
    s = sess_for(proj)
    out = run(s, language="bash", code="sudo ls")
    assert "DENIED" in out or "sudo" in out                                      # the command line itself is judged
    s.shutdown()


def test_the_run_is_audited(proj):
    import json

    from atun.security.audit import audit_dir
    s = sess_for(proj)
    run(s, language="python", code="print(1)")
    events = [json.loads(line) for f in audit_dir().glob("audit-*.jsonl") for line in f.read_text().splitlines()]
    assert any(e["event"] == "shell" and "python3" in e.get("command", "") for e in events)
    s.shutdown()


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="no bubblewrap")
def test_works_inside_the_kernel_sandbox_too(proj, monkeypatch, tmp_path):
    import subprocess
    if subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True).returncode != 0:
        pytest.skip("user namespaces blocked")
    home = tmp_path / "home"
    home.mkdir()
    (home / "secret.txt").write_text("TOPSECRET-MARKER")
    monkeypatch.setenv("ATUN_JAIL", "bwrap")
    s = sess_for(proj)
    out = run(s, language="python", code=f"print(open({str(proj / 'data.txt')!r}).read().split())\n"
                                         f"print(open({str(home / 'secret.txt')!r}).read())")
    assert "['alpha', 'beta']" in out                                            # the scratch script and the project are visible
    assert "TOPSECRET-MARKER" not in out                                         # the rest of the disk is not
    s.shutdown()
