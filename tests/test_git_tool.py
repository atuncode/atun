"""git tool against a real temporary repository."""
import subprocess

import pytest

from atun.runtime.session import Session
from atun.tools.git import build
from atun.tools.registry import make_tools


@pytest.fixture
def repo(tmp_path):
    def g(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "T")
    (tmp_path / "a.txt").write_text("one\ntwo\n")
    g("add", "-A")
    g("commit", "-qm", "first")
    return tmp_path


def tool(repo, mode="auto", **kw):
    s = Session(root=repo, mode=mode, **kw)
    return s, {t.name: t for t in make_tools(s)}["git"]


def test_read_actions(repo):
    s, git = tool(repo, mode="manual")                           # reads need no approval
    (repo / "a.txt").write_text("one\nTWO\n")
    assert "M a.txt" in git.invoke({"action": "status"})
    assert "-two" in git.invoke({"action": "diff", "path": "a.txt"}) and "+TWO" in git.invoke({"action": "diff", "path": "a.txt"})
    assert "first" in git.invoke({"action": "log", "n": 5})
    assert "one" in git.invoke({"action": "blame", "path": "a.txt", "start_line": 1, "end_line": 1})
    assert "first" in git.invoke({"action": "show"}) and "main" in git.invoke({"action": "branches"})


def test_commit_and_branch_follow_the_approval_policy(repo):
    s, git = tool(repo, mode="manual")
    asked = []
    s.confirm = lambda cmd, why: asked.append(cmd) or False
    (repo / "b.txt").write_text("x")
    assert "DECLINED" in git.invoke({"action": "commit", "message": "add b"})
    assert asked and "git commit" in asked[0]
    s.confirm = lambda cmd, why: True
    assert "add b" in git.invoke({"action": "commit", "message": "add b"})
    assert "add b" in git.invoke({"action": "log", "n": 1})
    git.invoke({"action": "switch", "name": "feature/x"})
    assert "feature/x" in git.invoke({"action": "status"})


def test_input_validation_and_plan_mode(repo):
    s, git = tool(repo)
    assert "needs a message" in git.invoke({"action": "commit"}) and "unknown action" in git.invoke({"action": "push"})
    s.plan_only = True
    assert "plan mode" in git.invoke({"action": "commit", "message": "m"}) and "main" in git.invoke({"action": "status"})


def test_messages_are_shell_quoted():
    cmd = build("commit", message="it's `bad`; rm -rf /")[0]
    assert "rm -rf /" in cmd and cmd.count("git commit") == 1 and "'\"'\"'" in cmd
