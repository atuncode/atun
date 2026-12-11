"""Which tests run, and where: the project the work is in (not where atun was started), with a command that suits it."""
import json
import sys

from atun.runtime.session import Session
from atun.tools.shell import detect_test_command, make_shell_tools, project_dir, with_cd


def pkg(path, scripts=None, deps=None):
    path.mkdir(parents=True, exist_ok=True)
    (path / "package.json").write_text(json.dumps({"scripts": scripts or {}, "devDependencies": deps or {}}))


def test_js_projects_get_the_check_that_fits(tmp_path):
    pkg(tmp_path / "a", {"test": "vitest run"})
    assert detect_test_command(tmp_path / "a") == "npm test --silent"
    pkg(tmp_path / "b", {"test": 'echo "Error: no test specified" && exit 1', "build": "next build"}, {"vitest": "3"})
    assert detect_test_command(tmp_path / "b") == "npx --no-install vitest run"          # npm's placeholder is not a test
    pkg(tmp_path / "c", {"build": "next build"})
    assert detect_test_command(tmp_path / "c") == "npm run build"
    pkg(tmp_path / "d", {})
    (tmp_path / "d" / "tsconfig.json").write_text("{}")
    assert detect_test_command(tmp_path / "d") == "npx --no-install tsc --noEmit"


def test_project_dir_finds_the_nearest_project_above_a_file(tmp_path):
    pkg(tmp_path / "web" / "front")
    (tmp_path / "web" / "front" / "src" / "app").mkdir(parents=True)
    f = tmp_path / "web" / "front" / "src" / "app" / "page.tsx"
    f.write_text("x")
    assert project_dir(f) == tmp_path / "web" / "front"
    assert project_dir(tmp_path / "web") is None or project_dir(tmp_path / "web") != tmp_path / "web" / "front"


def test_with_cd_only_when_the_shell_is_elsewhere(tmp_path):
    s = Session(root=tmp_path)
    assert with_cd(s, tmp_path, "npm test") == "npm test"
    sub = tmp_path / "front"
    sub.mkdir()
    assert with_cd(s, sub, "npm test") == f"cd {sub} && npm test"
    s.cwd = sub
    assert with_cd(s, sub, "npm test") == "npm test"


def test_run_tests_uses_the_sub_project_the_shell_is_in_not_the_launch_folder(tmp_path):
    """The reported failure: launched in a Python project, working in a Next.js sub-folder; /test ran `.venv/bin/python -m pytest` from the sub-folder."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_a(): pass\n")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").write_text("")
    front = tmp_path / "front"
    pkg(front, {"test": "echo JS-TESTS-RAN"})
    s = Session(root=tmp_path, mode="auto")
    s.cwd = front
    rt = next(t for t in make_shell_tools(s, lambda f: f) if t.name == "run_tests")
    out = rt.invoke({})
    assert "JS-TESTS-RAN" in out and "No such file" not in out
    s.shutdown()


def test_verification_runs_an_already_approved_test_command_in_auto_edit_mode(tmp_path, monkeypatch):
    from atun.core import verify
    from atun.security.permissions import prefix_key
    (tmp_path / "a.py").write_text("x = 1\n")
    s = Session(root=tmp_path, mode="auto-edit")
    cmd = f"{sys.executable} -m pytest -q -x -p no:cacheprovider"
    monkeypatch.setattr(verify, "detect_test_command", lambda root: cmd)
    r = verify.run(s, [], ["a.py"], "done", mode="on")
    assert any("tests not run (they ask" in l for l in r.lines)                  # not approved yet: says so
    s.approved.add(prefix_key(cmd))
    r = verify.run(s, [], ["a.py"], "done", mode="on")
    assert not any("tests not run (they ask" in l for l in r.lines)              # approved by the user: it runs, without asking again
