"""Reliability: the user's uncommitted work is protected, real file changes are reported, repeated failures are caught."""
import subprocess

import pytest

from atun.core.loops import LoopDetector
from atun.runtime import guard
from atun.runtime.session import Session
from atun.security.permissions import auto_ok
from atun.tools.registry import make_tools


@pytest.fixture
def repo(tmp_path):
    def g(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "T")
    (tmp_path / "script.sh").write_text("echo committed\n")
    g("add", "-A")
    g("commit", "-qm", "init")
    (tmp_path / "script.sh").write_text("echo MY UNCOMMITTED WORK\n")          # the user's edit
    (tmp_path / "notes.txt").write_text("untracked notes\n")
    return tmp_path


def tools(root, **kw):
    s = Session(root=root, mode="auto", **kw)
    return s, {t.name: t for t in make_tools(s)}


def test_state_and_diff_see_changed_new_and_cleaned_files(repo):
    before = guard.state(repo)
    assert set(before) == {"script.sh", "notes.txt"} and before["notes.txt"][0] == "??"
    (repo / "script.sh").write_text("echo changed by agent\n")
    (repo / "new.tgz").write_text("x")
    subprocess.run(["git", "-C", str(repo), "checkout", "script.sh"], check=True, capture_output=True)   # what the agent did
    marks = dict((p, m) for m, p in guard.diff_states(before, guard.state(repo)))
    assert marks == {"new.tgz": "+", "script.sh": "="}                                                  # script.sh is clean again: edits gone


def test_first_edit_takes_a_safety_copy_of_the_dirty_files_and_restore_brings_them_back(repo, monkeypatch):
    s, t = tools(repo)
    t["read_file"].invoke({"path": "script.sh"})
    t["write_file"].invoke({"path": "script.sh", "content": "echo agent version\n"})
    assert sorted(s.guard.saved()) == ["notes.txt", "script.sh"]
    subprocess.run(["git", "-C", str(repo), "checkout", "script.sh"], check=True, capture_output=True)   # even a destructive checkout...
    assert (repo / "script.sh").read_text() == "echo committed\n"
    assert s.guard.restore("script.sh") and (repo / "script.sh").read_text() == "echo MY UNCOMMITTED WORK\n"   # ...is recoverable
    assert not s.guard.restore("never-saved.txt")


def test_a_shell_command_that_may_modify_also_triggers_the_copy(repo):
    s, t = tools(repo)
    s.allow_mutating = True
    t["run_shell"].invoke({"command": "touch made-by-shell.txt"})
    assert "script.sh" in s.guard.saved()
    s2, t2 = tools(repo)
    t2["run_shell"].invoke({"command": "git status"})                           # read-only: no copy, no noise
    assert not s2.guard.taken


def test_nothing_happens_outside_git(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    s, t = tools(tmp_path)
    t["read_file"].invoke({"path": "a.txt"})
    t["write_file"].invoke({"path": "a.txt", "content": "y"})
    assert s.guard.saved() == [] and guard.state(tmp_path) == {}


@pytest.mark.parametrize("cmd", [
    "sed -i 's/a/b/' atun.SlackBuild", "sed -n -i.bak 's/a/b/' f", "sed -ni 's/a/b/p' f", "sed -Ei 's/a+/b/' f", "sed --in-place s/a/b/ f",
    "perl -pi -e 's/a/b/' f", "perl -i.bak -pe 's/a/b/' f", "perl -pie 's/a/b/' f", "perl -wpi -e 's/a/b/' f", "truncate -s 0 f",
    "cd x && sed -i s/a/b/ f", "make && perl -pi -e s/a/b/ f",
])
def test_in_place_shell_edits_are_never_auto_approved(cmd):
    assert not auto_ok(cmd)


@pytest.mark.parametrize("cmd", [
    "perl -Ilib t/basic.t", "perl -I lib -wc script.pl", "perl -MPOSIX -le 'print floor(2.5)'", "perl -Ilib -Mstrict t/a.t", "perl -lne 'print' f",
    "prove -lr t", "sed -n 's/a/b/p' f", "sed -e 's/a/b/' f", "sed --posix s/a/b/ f", "sed -s -n 1p a b", "perl script.pl --input data.txt",
])
def test_ordinary_perl_and_sed_commands_are_not_mistaken_for_in_place_edits(cmd):
    from atun.security.permissions import in_place_edit
    assert not in_place_edit(cmd), cmd


def test_the_same_failure_reworded_is_caught_even_when_the_command_changes():
    d = LoopDetector()
    out = "[exit 1]\nSource file atun-code-0.1.0.tar.gz not found"
    verdicts = [d.observe("run_shell", {"command": c}, out) for c in (
        "cd slackbuild && ./atun.SlackBuild", "cd slackbuild && VERSION=0.1.0 ./atun.SlackBuild", "cd slackbuild && TMP=/tmp/x ./atun.SlackBuild")]
    assert verdicts == [None, None, "nudge"] and "failed the same way 3 times" in d.message and "only asked you to test" in d.message
    more = [d.observe("run_shell", {"command": f"./atun.SlackBuild {i}"}, out) for i in range(5)]
    assert "stop" in more
    ok = LoopDetector()
    assert [ok.observe("run_shell", {"command": f"echo {i}"}, "[exit 0]\nok") for i in range(8)] == [None] * 8


def test_heredoc_bodies_and_comments_are_not_paths(tmp_path):
    from atun.security.jail import path_tokens, strip_inert_text
    cmd = ("# Just generate it in docs/.\ncat <<EOF > docs/a.dot\n"
           "digraph G { A [label=\"SSH/IDE\\n(Ollama/Cloud)\"]; B [label=\"/\"] }\nEOF\ndot -Tsvg docs/a.dot -o docs/a.svg")
    assert "Ollama" not in strip_inert_text(cmd) and "dot -Tsvg" in strip_inert_text(cmd)
    (tmp_path / "docs").mkdir()
    assert all(str(p).startswith(str(tmp_path.resolve())) for p in path_tokens(cmd, tmp_path))              # nothing outside the project
    assert [p.name for p in path_tokens("cat <<'X'\n/etc/passwd\nX\nls /etc", tmp_path)] == ["etc"]          # only the real argument counts


def test_pip_install_into_the_system_python_always_asks_but_a_project_venv_is_fine():
    assert not auto_ok("pip install langchain-core") and not auto_ok("python3 -m pip install -r requirements.txt")
    assert auto_ok(".venv/bin/pip install langchain-core")


def test_tests_use_the_project_venv_python_when_present(tmp_path):
    from atun.tools.shell import detect_test_command
    (tmp_path / "test_a.py").write_text("def test_a(): pass\n")
    assert detect_test_command(tmp_path) == "python -m pytest -q -x"
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").write_text("")
    assert detect_test_command(tmp_path) == ".venv/bin/python -m pytest -q -x"
