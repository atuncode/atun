import json
from pathlib import Path

import pytest

from atun.config import config_dir, managed_dir
from atun.runtime.session import Session
from atun.security.policy import Policy, load_policy, rule_matches, trust_project


def write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "proj"
    r.mkdir()
    return r


@pytest.mark.parametrize("rule,kind,target,want", [
    ("Bash(npm test:*)", "Bash", "npm test", True),
    ("Bash(npm test:*)", "Bash", "npm test -- --watch", True),
    ("Bash(npm test:*)", "Bash", "npm testing", False),
    ("Bash(git push:*)", "Bash", "git push origin main", True),
    ("Bash(rm -rf *)", "Bash", "rm -rf build", True),
    ("Bash", "Bash", "anything at all", True),
    ("Bash(ls)", "Bash", "ls -la", False),
    ("Read(.env)", "Read", ".env", True),
    ("Read(.env)", "Read", "deploy/.env", True),
    ("Read(.env)", "Read", "environment.md", False),
    ("Read(**/*.pem)", "Read", "a/b/key.pem", True),
    ("Edit(src/**)", "Edit", "src/a/b.py", True),
    ("Edit(src/**)", "Edit", "lib/a.py", False),
    ("Edit(infra/*.tf)", "Edit", "infra/main.tf", True),
    ("Edit(infra/*.tf)", "Edit", "infra/mod/main.tf", False),
    ("Write(docs/**)", "Edit", "docs/x.md", True),            # Write is an alias of Edit
    ("Read(secrets)", "Read", "a/secrets/key.txt", True),     # bare directory name matches anywhere
    ("Edit(src/**)", "Bash", "src/a", False),                 # wrong tool kind
])
def test_rule_matching(rule, kind, target, want):
    assert rule_matches(rule, kind, target, "/abs/" + target) is want


def test_decide_order_deny_over_ask_over_allow():
    p = Policy(allow=["Bash(git:*)"], ask=["Bash(git push:*)"], deny=["Bash(git push --force:*)"])
    assert p.decide("Bash", "git status") == "allow"
    assert p.decide("Bash", "git push origin") == "ask"
    assert p.decide("Bash", "git push --force origin") == "deny"
    assert p.decide("Bash", "ls") is None


def test_compound_commands_are_checked_per_segment():
    p = Policy(allow=["Bash(npm test:*)"], deny=["Bash(rm:*)"])
    assert p.decide("Bash", "npm test") == "allow"
    assert p.decide("Bash", "npm test && rm -rf /") == "deny"       # a denied segment taints the whole line
    assert p.decide("Bash", "npm test && curl x") is None            # allow needs EVERY segment allowed
    assert p.decide("Bash", "npm test | tee out") is None


def test_layers_merge_and_deny_always_wins(root):
    write(managed_dir() / "managed-settings.json", {"permissions": {"deny": ["Bash(curl:*)"]}})
    write(config_dir() / "settings.json", {"permissions": {"allow": ["Bash(make:*)"]}})
    write(root / ".atun" / "settings.json", {"permissions": {"allow": ["Bash(curl:*)"], "deny": ["Read(.env)"]}})
    p = load_policy(root)
    assert p.pending_trust is not None                       # project allow is not trusted yet
    assert p.decide("Bash", "curl http://x") == "deny"
    assert p.decide("Bash", "make all") == "allow"
    assert p.decide("Read", ".env") == "deny"                # a project's deny/ask applies immediately
    trust_project(root, p.pending_trust)
    p2 = load_policy(root)
    assert p2.pending_trust is None and "Bash(curl:*)" in p2.allow
    assert p2.decide("Bash", "curl http://x") == "deny"      # still denied: allow can never beat another layer's deny


def test_project_allow_and_hooks_need_trust_and_changes_revoke_it(root):
    cfg = {"permissions": {"allow": ["Bash(make:*)"]},
           "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "true"}]}]}}
    write(root / ".atun" / "settings.json", cfg)
    p = load_policy(root)
    assert p.decide("Bash", "make") is None and not p.hooks and p.pending_trust
    trust_project(root, p.pending_trust)
    p = load_policy(root)
    assert p.decide("Bash", "make") == "allow" and p.hooks["PreToolUse"]
    cfg["permissions"]["allow"].append("Bash(rm:*)")                 # repo changes its own rules -> trust is void
    write(root / ".atun" / "settings.json", cfg)
    p = load_policy(root)
    assert p.decide("Bash", "make") is None and p.pending_trust


def test_local_layer_is_also_gated(root):
    write(root / ".atun" / "settings.local.json", {"permissions": {"allow": ["Bash(make:*)"]}})
    assert load_policy(root).pending_trust


def test_unreadable_managed_file_fails_closed(root):
    write(managed_dir() / "managed-settings.json", "{ this is not json")
    write(config_dir() / "settings.json", {"permissions": {"allow": ["Bash(make:*)"]}})
    p = load_policy(root)
    assert p.locked and p.problems
    assert p.decide("Bash", "make") is None                   # allow rules ignored while locked
    assert Session(root=root, mode="auto").mode == "manual"   # auto mode unavailable


def test_max_mode_is_a_ceiling_lowest_wins(root):
    write(managed_dir() / "managed-settings.json", {"permissions": {"maxMode": "auto-edit"}})
    assert Session(root=root, mode="auto").mode == "auto-edit"
    s = Session(root=root, mode="manual")
    assert s.set_mode("auto") == "auto-edit"
    write(config_dir() / "settings.json", {"permissions": {"maxMode": "manual"}})   # a lower layer may tighten further
    assert Session(root=root, mode="auto").mode == "manual"


def test_default_mode_is_clamped_to_ceiling(root):
    write(config_dir() / "settings.json", {"permissions": {"defaultMode": "auto", "maxMode": "auto-edit"}})
    assert load_policy(root).default_mode == "auto-edit"


def test_managed_only_flags(root):
    hook = {"PreToolUse": [{"hooks": [{"command": "true"}]}]}
    write(managed_dir() / "managed-settings.json",
          {"allowManagedPermissionRulesOnly": True, "allowManagedHooksOnly": True,
           "permissions": {"allow": ["Bash(ls:*)"]}, "hooks": {"Stop": [{"hooks": [{"command": "true"}]}]}})
    write(config_dir() / "settings.json", {"permissions": {"allow": ["Bash(make:*)"], "deny": ["Bash(x:*)"]}, "hooks": hook})
    p = load_policy(root)
    assert p.allow == ["Bash(ls:*)"] and "PreToolUse" not in p.hooks and "Stop" in p.hooks
    assert "Bash(x:*)" in p.deny                              # tightening from lower layers is still honoured


def test_disable_all_hooks_never_disables_managed(root):
    write(managed_dir() / "managed-settings.json", {"hooks": {"Stop": [{"hooks": [{"command": "true"}]}]}})
    write(config_dir() / "settings.json", {"disableAllHooks": True, "hooks": {"PreToolUse": [{"hooks": [{"command": "true"}]}]}})
    p = load_policy(root)
    assert "Stop" in p.hooks and "PreToolUse" not in p.hooks


def test_instruction_mode_managed_beats_user(root):
    write(config_dir() / "settings.json", {"instructionFiles": "claude-md"})
    assert load_policy(root).instruction_files == "claude-md"
    write(managed_dir() / "managed-settings.json", {"instructionFiles": "managed-only"})
    assert load_policy(root).instruction_files == "managed-only"


def test_allowed_providers_intersect(root):
    write(managed_dir() / "managed-settings.json", {"permissions": {"allowedProviders": ["ollama", "anthropic"]}})
    write(config_dir() / "settings.json", {"permissions": {"allowedProviders": ["ollama", "deepseek"]}})
    assert load_policy(root).allowed_providers == ["ollama"]
