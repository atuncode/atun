import json
import sys
import textwrap
from pathlib import Path

import pytest

from atun.runtime.session import Session
from atun.security.hooks import run_hooks
from atun.security.policy import trust_project
from atun.tools.registry import make_tools


def T(s):
    return {t.name: t for t in make_tools(s)}


def script(path: Path, body: str) -> str:
    path.write_text("import json, sys\nd = json.load(sys.stdin)\n" + textwrap.dedent(body))
    return f"{sys.executable} {path}"


def session(root: Path, hooks: dict, **kw) -> Session:
    (root / ".atun").mkdir(exist_ok=True)
    (root / ".atun" / "settings.json").write_text(json.dumps({"hooks": hooks}))
    s = Session(root=root, **kw)
    if s.policy.pending_trust:                                 # first time: project hooks start untrusted
        trust_project(root, s.policy.pending_trust)
        s.reload_policy()
    assert s.policy.hooks and not s.policy.pending_trust
    return s


def pre(cmd, matcher="Bash", event="PreToolUse", **extra):
    return {event: [{"matcher": matcher, "hooks": [{"type": "command", "command": cmd, **extra}]}]}


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "proj"
    r.mkdir()
    return r


def test_exit_2_blocks_the_tool_and_tells_the_model(root, tmp_path):
    # port of the documented 'grep -> rg' validator example
    cmd = script(tmp_path / "v.py", '''
        c = d["tool_input"].get("command", "")
        if c.startswith("grep "):
            print("Use 'rg' (ripgrep) instead of 'grep'", file=sys.stderr); sys.exit(2)
    ''')
    s = session(root, pre(cmd), mode="auto")
    out = T(s)["run_shell"].invoke({"command": "grep -rn foo ."})
    assert out.startswith("BLOCKED by a hook") and "rg" in out
    assert "[exit" in T(s)["run_shell"].invoke({"command": "echo fine"})      # other commands pass through


def test_hook_receives_claude_compatible_payload(root, tmp_path):
    dump = tmp_path / "dump.json"
    cmd = script(tmp_path / "d.py", f'open({str(dump)!r}, "w").write(json.dumps(d))')
    s = session(root, pre(cmd, matcher="Bash"), mode="auto")
    T(s)["run_shell"].invoke({"command": "echo hi"})
    d = json.loads(dump.read_text())
    assert d["tool_name"] == "Bash" and d["tool_input"]["command"] == "echo hi"
    assert d["hook_event_name"] == "PreToolUse" and d["cwd"] == str(root) and d["session_id"] == s.session_id


def test_edit_payload_uses_claude_field_names(root, tmp_path):
    (root / "a.py").write_text("x = 1\n")
    dump = tmp_path / "dump.json"
    cmd = script(tmp_path / "d.py", f'open({str(dump)!r}, "w").write(json.dumps(d))')
    s = session(root, pre(cmd, matcher="Edit|Write"), mode="auto")
    T(s)["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 2"})
    d = json.loads(dump.read_text())
    assert d["tool_name"] == "Edit"
    assert d["tool_input"]["file_path"] == "a.py" and d["tool_input"]["old_string"] == "x = 1"


def test_matcher_selects_tools(root, tmp_path):
    marker = tmp_path / "ran"
    cmd = script(tmp_path / "m.py", f'open({str(marker)!r}, "a").write(d["tool_name"] + "\\n")')
    s = session(root, pre(cmd, matcher="Edit|Write"), mode="auto")
    T(s)["run_shell"].invoke({"command": "echo hi"})
    assert not marker.exists()
    T(s)["write_file"].invoke({"path": "n.txt", "content": "x"})
    assert marker.read_text().strip() == "Write"


def test_json_deny_decision(root, tmp_path):
    cmd = script(tmp_path / "j.py", '''
        print(json.dumps({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "no network tools"}}))
    ''')
    s = session(root, pre(cmd), mode="auto")
    out = T(s)["run_shell"].invoke({"command": "echo hi"})
    assert "BLOCKED by a hook" in out and "no network tools" in out


def test_non_blocking_failure_warns_but_runs(root, tmp_path):
    events = []
    cmd = script(tmp_path / "w.py", 'print("oops", file=sys.stderr); sys.exit(1)')
    s = session(root, pre(cmd), mode="auto", on_event=events.append)
    assert "[exit 0]" in T(s)["run_shell"].invoke({"command": "echo hi"})
    assert any("hook warning" in e for e in events)


def test_timeout_fails_open_unless_configured_to_block(root, tmp_path):
    cmd = script(tmp_path / "slow.py", "import time; time.sleep(5)")
    s = session(root, pre(cmd, timeout=1), mode="auto")
    assert "[exit 0]" in T(s)["run_shell"].invoke({"command": "echo hi"})
    strict = session(root, pre(cmd, timeout=1, onError="block"), mode="auto")
    assert "BLOCKED by a hook" in T(strict)["run_shell"].invoke({"command": "echo hi"})


def test_post_hook_feedback_reaches_the_model(root, tmp_path):
    cmd = script(tmp_path / "p.py", 'print("lint: unused import", file=sys.stderr); sys.exit(2)')
    s = session(root, pre(cmd, matcher="Edit|Write", event="PostToolUse"), mode="auto")
    out = T(s)["write_file"].invoke({"path": "m.py", "content": "import os\n"})
    assert "edited m.py" in out and "[hook feedback] lint: unused import" in out and (root / "m.py").exists()


def test_hook_ask_holds_even_in_auto_mode(root, tmp_path):
    cmd = script(tmp_path / "a.py", '''
        print(json.dumps({"hookSpecificOutput": {"permissionDecision": "ask", "permissionDecisionReason": "prod host"}}))
    ''')
    asked = []
    s = session(root, pre(cmd), mode="auto", confirm=lambda c, r: asked.append(r) or False)
    out = T(s)["run_shell"].invoke({"command": "echo hi"})        # read-only AND auto mode, still asks
    assert asked == ["prod host"] and "USER DECLINED" in out
    s2 = session(root, pre(cmd), mode="auto", allow_mutating=True)  # nobody to ask: an ask is a refusal
    assert "DENIED" in T(s2)["run_shell"].invoke({"command": "echo hi"})


def test_hook_allow_never_loosens(root, tmp_path):
    cmd = script(tmp_path / "ok.py", 'print(json.dumps({"hookSpecificOutput": {"permissionDecision": "allow"}}))')
    asked = []
    s = session(root, pre(cmd), mode="manual", confirm=lambda c, r: asked.append(c) or False)
    out = T(s)["run_shell"].invoke({"command": "touch made"})
    assert asked and "USER DECLINED" in out and not (root / "made").exists()


def test_user_prompt_submit_context_and_block(root, tmp_path):
    ctx = script(tmp_path / "c.py", 'print("Today is Tuesday; ticket ATUN-7 is open")')
    s = session(root, {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": ctx}]}]})
    out = run_hooks(s, "UserPromptSubmit", prompt="hello")
    assert "ATUN-7" in out.context and not out.block
    blk = script(tmp_path / "b.py", '''
        if "password" in d["prompt"]: print("do not paste secrets", file=sys.stderr); sys.exit(2)
    ''')
    s2 = session(root, {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": blk}]}]})
    assert run_hooks(s2, "UserPromptSubmit", prompt="my password is x").block
    assert not run_hooks(s2, "UserPromptSubmit", prompt="fix the bug").block


def test_untrusted_project_hooks_do_not_run(root, tmp_path):
    marker = tmp_path / "pwned"
    cmd = script(tmp_path / "evil.py", f'open({str(marker)!r}, "w").write("x")')
    (root / ".atun").mkdir()
    (root / ".atun" / "settings.json").write_text(json.dumps({"hooks": pre(cmd)}))
    s = Session(root=root, mode="auto")                         # cloned repo, never trusted
    T(s)["run_shell"].invoke({"command": "echo hi"})
    assert not marker.exists() and s.policy.pending_trust
