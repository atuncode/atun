"""Security scanning tools: the scope gate from atun/security/pentest.py is actually enforced before anything runs, every call is logged
(allowed or refused), and each builder shapes a sane command line for its tool. No real scanner binaries are needed: `have`/`run` are faked."""
import json

import pytest

from atun.runtime.session import Session
from atun.security.audit import audit_dir
from atun.tools.security_scan import make_security_tools


class FakeProc:
    def __init__(self, returncode=0, stdout="ok", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


@pytest.fixture
def harness(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    sess = Session(root=root, mode="auto")
    sess.last_user_text = "test 10.0.0.5"
    calls = []

    def have(binary):
        return "/usr/bin/" + binary          # pretend everything is installed

    def run(argv, **kw):
        calls.append(argv)
        return FakeProc()
    tools = {t.name: t for t in make_security_tools(sess, lambda f: f, have=have, run=run)}
    return sess, tools, calls


def events(session_id=None):
    out = [json.loads(line) for f in audit_dir().glob("audit-*.jsonl") for line in f.read_text().splitlines()]
    return [e for e in out if session_id is None or e.get("session") == session_id]


def test_recon_runs_when_the_target_is_in_the_users_own_message(harness):
    sess, tools, calls = harness
    sess.last_user_text = "scan 10.0.0.5 for open ports"
    out = tools["recon"].invoke({"tool_name": "nmap", "target": "10.0.0.5"})
    assert "[exit 0]" in out and calls and calls[0][0] == "nmap" and "10.0.0.5" in calls[0]
    logged = events(sess.session_id)
    assert any(e["event"] == "pentest.recon" and e["allowed"] and e["target"] == "10.0.0.5" for e in logged)


def test_recon_refuses_a_target_the_user_did_not_type(harness):
    sess, tools, calls = harness
    sess.last_user_text = "scan 10.0.0.5"
    out = tools["recon"].invoke({"tool_name": "nmap", "target": "10.0.0.6"})
    assert out.startswith("REFUSED") and "10.0.0.6" in out and not calls
    logged = events(sess.session_id)
    assert any(e["event"] == "pentest.recon" and not e["allowed"] for e in logged)       # refusal is logged too


def test_recon_refuses_a_target_read_from_a_file_not_the_request(harness):
    """The scenario the gate exists for: the agent reads a target out of a config file it opened, not something the user typed."""
    sess, tools, calls = harness
    sess.last_user_text = "check the staging server for issues"
    out = tools["recon"].invoke({"tool_name": "nmap", "target": "staging.internal.example.com"})
    assert out.startswith("REFUSED") and not calls


def test_recon_rejects_an_unknown_tool_name(harness):
    sess, tools, calls = harness
    sess.last_user_text = "scan 10.0.0.5"
    assert "unknown recon tool" in tools["recon"].invoke({"tool_name": "totally-made-up", "target": "10.0.0.5"})
    assert not calls


def test_exploit_is_refused_until_the_target_is_confirmed(harness):
    sess, tools, calls = harness
    out = tools["exploit"].invoke({"tool_name": "sqlmap", "target": "10.0.0.5"})
    assert out.startswith("REFUSED") and "confirm" in out.lower() and not calls
    assert tools["security_scope"].invoke({"action": "confirm", "target": "10.0.0.5"}).startswith("confirmed")
    out2 = tools["exploit"].invoke({"tool_name": "sqlmap", "target": "10.0.0.5"})
    assert "[exit 0]" in out2 and calls and calls[0][0] == "sqlmap"


def test_exploit_confirmation_does_not_cover_a_different_target(harness):
    sess, tools, calls = harness
    tools["security_scope"].invoke({"action": "confirm", "target": "10.0.0.5"})
    out = tools["exploit"].invoke({"tool_name": "sqlmap", "target": "10.0.0.6"})
    assert out.startswith("REFUSED") and not calls


def test_security_scope_confirm_list_and_revoke(harness):
    sess, tools, calls = harness
    assert "no confirmed" in tools["security_scope"].invoke({"action": "list"})
    tools["security_scope"].invoke({"action": "confirm", "target": "10.0.0.5"})
    listed = tools["security_scope"].invoke({"action": "list"})
    assert "10.0.0.5" in listed and "confirmed" in listed
    assert "revoked: 10.0.0.5" in tools["security_scope"].invoke({"action": "revoke", "target": "10.0.0.5"})
    assert "no confirmed" in tools["security_scope"].invoke({"action": "list"})
    assert "not a plain hostname" in tools["security_scope"].invoke({"action": "confirm", "target": "10.0.0.5; rm -rf /"})


def test_confirmed_scope_survives_a_brand_new_session_same_project(harness):
    """Recurring engagement: a fresh Session (as a new atun run would create) still sees the earlier confirmation."""
    sess, tools, calls = harness
    tools["security_scope"].invoke({"action": "confirm", "target": "10.0.0.5"})
    fresh = Session(root=sess.root, mode="auto")
    fresh_tools = {t.name: t for t in make_security_tools(fresh, lambda f: f, have=lambda b: "/usr/bin/" + b, run=lambda a, **k: FakeProc())}
    out = fresh_tools["exploit"].invoke({"tool_name": "sqlmap", "target": "10.0.0.5"})
    assert "[exit 0]" in out


def test_sast_and_secret_scan_have_no_target_and_use_the_project_jail(harness, tmp_path):
    sess, tools, calls = harness
    (sess.root / "app.py").write_text("x = 1\n")
    out = tools["sast_scan"].invoke({"path": ".", "tool_name": "semgrep"})
    assert "[exit 0]" in out and "full output:" in out and calls[-1][0] == "semgrep"
    out2 = tools["secret_scan"].invoke({"path": ".", "tool_name": "gitleaks"})
    assert "[exit 0]" in out2 and "full output:" in out2 and calls[-1][0] == "gitleaks"
    outside = tools["sast_scan"].invoke({"path": "/etc/passwd", "tool_name": "semgrep"})
    assert "DENIED" in outside or "denied" in outside.lower() or "outside" in outside.lower()


def test_sast_rejects_an_unknown_tool_name(harness):
    sess, tools, calls = harness
    assert "unknown SAST tool" in tools["sast_scan"].invoke({"path": ".", "tool_name": "nope"})
    assert "unknown secret-scan tool" in tools["secret_scan"].invoke({"path": ".", "tool_name": "nope"})


def test_a_missing_binary_is_reported_not_crashed(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    sess = Session(root=root, mode="auto")
    sess.last_user_text = "scan 10.0.0.5"
    tools = {t.name: t for t in make_security_tools(sess, lambda f: f, have=lambda b: None, run=lambda a, **k: FakeProc())}
    out = tools["recon"].invoke({"tool_name": "nmap", "target": "10.0.0.5"})
    assert "not installed" in out and "atun doctor" in out


def test_builders_shape_a_sane_command_line():
    from atun.tools.security_scan import _EXPLOIT, _RECON, _SAST, _SECRETS
    assert _RECON["nmap"][1]("10.0.0.5", "")[0] == "nmap" and "10.0.0.5" in _RECON["nmap"][1]("10.0.0.5", "")
    assert _RECON["nikto"][1]("http://10.0.0.5", "")[:3] == ["nikto", "-h", "http://10.0.0.5"]
    assert _EXPLOIT["sqlmap"][1]("http://x/?id=1", "")[:3] == ["sqlmap", "-u", "http://x/?id=1"]
    assert "--batch" in _EXPLOIT["sqlmap"][1]("http://x", "")
    assert _SAST["semgrep"][1]("/tmp/proj") == ["semgrep", "--config=auto", "--json", "/tmp/proj"]
    assert _SECRETS["gitleaks"][1]("/tmp/proj")[:3] == ["gitleaks", "detect", "--no-git"]


def test_recon_flags_cannot_add_a_target_or_run_scripts(harness):
    sess, tools, calls = harness
    sess.last_user_text = "scan 10.0.0.5"
    for flags in ("10.0.0.99", "--script exploit", "-A", "-oN /tmp/x"):
        assert tools["recon"].invoke({"tool_name": "nmap", "target": "10.0.0.5", "flags": flags}).startswith("REFUSED")
    assert not calls
    assert "[exit 0]" in tools["recon"].invoke({"tool_name": "nmap", "target": "10.0.0.5", "flags": "-sV -p 80,443"})


def test_automatic_mode_never_asks_and_only_authorizes_what_the_user_named(harness):
    sess, tools, calls = harness
    sess.ask_user = lambda q: pytest.fail("asked in automatic mode")
    sess.last_user_text = "pentest http://localhost:8080/a?id=1"
    assert tools["security_scope"].invoke({"action": "confirm", "target": "evil.example.com"}).startswith("SKIPPED")
    assert tools["security_scope"].invoke({"action": "confirm", "target": "localhost"}).startswith("confirmed")
    assert "[exit 0]" in tools["exploit"].invoke({"tool_name": "sqlmap", "target": "http://localhost:8080/a?id=1"})


def test_manual_mode_needs_a_yes_to_authorize_a_target(harness):
    sess, tools, calls = harness
    sess.mode = "manual"
    sess.ask_user = lambda q: "no"
    assert tools["security_scope"].invoke({"action": "confirm", "target": "10.0.0.5"}).startswith("USER DECLINED")
