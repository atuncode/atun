import json

import pytest

from atun.config import config_dir, managed_dir
from atun.runtime.session import Session
from atun.tools.registry import make_tools


def T(s):
    return {t.name: t for t in make_tools(s)}


def user_rules(**perm):
    f = config_dir() / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"permissions": perm}))


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "proj"
    r.mkdir()
    return r


def test_deny_rule_blocks_commands_even_in_auto_mode(root):
    user_rules(deny=["Bash(touch:*)"])
    s = Session(root=root, mode="auto")
    assert "DENIED by a permission rule" in T(s)["run_shell"].invoke({"command": "touch x"})
    assert not (root / "x").exists()


def test_deny_edit_rule(root):
    (root / "infra").mkdir()
    (root / "infra" / "main.tf").write_text('resource "a" "b" {}\n')
    user_rules(deny=["Edit(infra/**)"])
    s = Session(root=root, mode="auto")
    t = T(s)
    assert "DENIED by a permission rule" in t["write_file"].invoke({"path": "infra/new.tf", "content": "x"})
    assert "DENIED" in t["edit_file"].invoke({"path": "infra/main.tf", "old": "a", "new": "c"})
    assert "DENIED" in t["replace_lines"].invoke({"path": "infra/main.tf", "start_line": 1, "end_line": 1, "new": "x"})
    assert (root / "infra" / "main.tf").read_text() == 'resource "a" "b" {}\n'
    assert "edited" in t["write_file"].invoke({"path": "ok.txt", "content": "x"})


def test_deny_read_rule_hides_files_everywhere(root):
    (root / "secrets").mkdir()
    (root / "secrets" / "keys.py").write_text("def hidden_func():\n    return 'TOPSECRET'\n")
    (root / "app.py").write_text("def visible():\n    return 1\n")
    user_rules(deny=["Read(secrets/**)"])
    t = T(Session(root=root, mode="auto"))
    assert "DENIED" in t["read_file"].invoke({"path": "secrets/keys.py"})
    assert "TOPSECRET" not in t["search"].invoke({"pattern": "TOPSECRET"})
    assert "keys.py" not in t["glob"].invoke({"pattern": "**/*.py"})
    assert "hidden_func" not in t["repo_map"].invoke({}) and "visible" in t["repo_map"].invoke({})
    assert "hidden_func" not in t["find_symbol"].invoke({"name": "hidden_func"}).split("references")[0]


def test_ask_rule_forces_prompt_even_for_readonly_and_in_auto(root):
    user_rules(ask=["Bash(git status:*)", "Bash(echo:*)"])
    asked = []
    s = Session(root=root, mode="auto", confirm=lambda c, r: asked.append(c) or False)
    assert "USER DECLINED" in T(s)["run_shell"].invoke({"command": "echo hi"})
    assert asked == ["echo hi"]
    s2 = Session(root=root, mode="auto", allow_mutating=True)               # nobody to answer -> refusal
    assert "DENIED" in T(s2)["run_shell"].invoke({"command": "echo hi"})


def test_always_approval_does_not_override_an_ask_rule(root):
    user_rules(ask=["Bash(echo:*)"])
    asked = []
    s = Session(root=root, mode="manual", confirm=lambda c, r: asked.append(c) or True)
    s.approved.add("echo hi")
    T(s)["run_shell"].invoke({"command": "echo hi"})
    assert asked == ["echo hi"]


def test_allow_rule_skips_prompt_in_manual_but_not_in_plan_mode(root):
    user_rules(allow=["Bash(touch:*)"])
    s = Session(root=root, mode="manual", confirm=lambda c, r: pytest.fail("should not ask"))
    T(s)["run_shell"].invoke({"command": "touch made"})
    assert (root / "made").exists()
    plan = Session(root=root, mode="manual", plan_only=True)
    assert "plan mode" in T(plan)["run_shell"].invoke({"command": "touch other"})
    assert not (root / "other").exists()


def test_allow_rule_cannot_unlock_the_hard_deny_list(root):
    user_rules(allow=["Bash(sudo:*)"])
    assert "DENIED" in T(Session(root=root, mode="auto"))["run_shell"].invoke({"command": "sudo ls"})


def test_edit_rules_ask_and_allow(root):
    user_rules(ask=["Edit(core/**)"], allow=["Edit(docs/**)"])
    asked = []
    s = Session(root=root, mode="auto-edit", confirm_edit=lambda p, d: asked.append(p) or False)
    assert "USER DECLINED" in T(s)["write_file"].invoke({"path": "core/a.py", "content": "x"})   # ask holds in auto-edit
    assert asked == ["core/a.py"] and not (root / "core").exists()
    m = Session(root=root, mode="manual", confirm_edit=lambda p, d: pytest.fail("allowed path must not ask"))
    assert "edited" in T(m)["write_file"].invoke({"path": "docs/a.md", "content": "# a"})        # allow skips the prompt
    other = Session(root=root, mode="manual", confirm_edit=lambda p, d: asked.append(p) or True)
    T(other)["write_file"].invoke({"path": "src/a.py", "content": "x"})
    assert asked[-1] == "src/a.py"


def test_locked_managed_settings_turn_auto_into_manual(root):
    (managed_dir()).mkdir(parents=True)
    (managed_dir() / "managed-settings.json").write_text("not json")
    asked = []
    s = Session(root=root, mode="auto", confirm=lambda c, r: asked.append(c) or False)
    T(s)["run_shell"].invoke({"command": "touch x"})
    assert asked == ["touch x"]


def test_max_mode_ceiling_applies_to_actions(root):
    managed_dir().mkdir(parents=True)
    (managed_dir() / "managed-settings.json").write_text(json.dumps({"permissions": {"maxMode": "manual"}}))
    asked = []
    s = Session(root=root, mode="auto", confirm=lambda c, r: asked.append(c) or False)
    assert s.mode == "manual"
    T(s)["run_shell"].invoke({"command": "touch x"})
    assert asked
