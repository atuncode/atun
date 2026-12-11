
import pytest

from atun.runtime.session import Session
from atun.tools.registry import make_tools


def tools(sess):
    return {t.name: t for t in make_tools(sess)}


@pytest.fixture
def proj(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    return tmp_path


def test_manual_edit_declined_does_not_write(proj):
    seen = []
    s = Session(root=proj, mode="manual", confirm_edit=lambda p, d: seen.append(d) or False)
    out = tools(s)["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 2"})
    assert "DECLINED" in out and (proj / "a.py").read_text() == "x = 1\n"
    assert "-x = 1" in seen[0] and "+x = 2" in seen[0]      # user was shown the diff


def test_manual_edit_approved_writes(proj):
    s = Session(root=proj, mode="manual", confirm_edit=lambda p, d: True)
    tools(s)["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 2"})
    assert (proj / "a.py").read_text() == "x = 2\n"


def test_manual_noninteractive_denies_edit(proj):
    s = Session(root=proj, mode="manual")                    # no confirm callback, allow_mutating False
    out = tools(s)["write_file"].invoke({"path": "b.py", "content": "y"})
    assert "DECLINED" in out and not (proj / "b.py").exists()


def test_auto_edit_writes_without_asking(proj):
    s = Session(root=proj, mode="auto-edit", confirm_edit=lambda p, d: pytest.fail("should not ask"))
    tools(s)["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 3"})
    assert (proj / "a.py").read_text() == "x = 3\n"


def test_plan_mode_blocks_writes(proj):
    s = Session(root=proj, mode="auto", plan_only=True)
    out = tools(s)["write_file"].invoke({"path": "a.py", "content": "z"})
    assert "plan mode" in out and (proj / "a.py").read_text() == "x = 1\n"


def test_path_escape_blocked(proj):
    s = Session(root=proj, mode="auto")
    out = tools(s)["read_file"].invoke({"path": "../../etc/passwd"})
    assert "outside the project jail" in out


def test_shell_gating_by_mode(proj):
    asked = []
    manual = Session(root=proj, mode="manual", confirm=lambda c, r: asked.append(c) or False)
    assert "USER DECLINED" in tools(manual)["run_shell"].invoke({"command": "touch made.txt"})
    assert not (proj / "made.txt").exists() and asked == ["touch made.txt"]

    auto = Session(root=proj, mode="auto", confirm=lambda c, r: asked.append(c) or False)
    tools(auto)["run_shell"].invoke({"command": "touch made.txt"})       # local command: runs without asking
    assert (proj / "made.txt").exists() and len(asked) == 1

    # cloud mutation still asks in auto mode (declined here -> nothing runs)
    out = tools(auto)["run_shell"].invoke({"command": "aws ec2 terminate-instances --instance-ids i-1"})
    assert "USER DECLINED" in out and len(asked) == 2


def test_read_only_commands_never_ask(proj):
    s = Session(root=proj, mode="manual", confirm=lambda c, r: pytest.fail("asked for read-only"))
    assert "[exit 0]" in tools(s)["run_shell"].invoke({"command": "ls"})


def test_ask_user_tool(proj):
    s = Session(root=proj, ask_user=lambda q: "postgres")
    assert tools(s)["ask_user"].invoke({"question": "which db?"}) == "postgres"
    assert "no user available" in tools(Session(root=proj))["ask_user"].invoke({"question": "?"})
