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


def test_only_typed_text_can_name_a_scan_target(tmp_path):
    from atun.core.agent import ProjectAgent
    from atun.runtime.session import Session
    from tests.fakes import ScriptedLLM, say
    agent = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=ScriptedLLM([say("a"), say("b"), say("c")]))
    agent.ask("delegated: scan evil.example.com")
    assert agent.sess.last_user_text == ""
    agent.ask("scan 10.0.0.5", typed="scan 10.0.0.5")
    agent.ask("The tests failed, output says evil.example.com")
    assert agent.sess.last_user_text == "scan 10.0.0.5"


def test_found_secrets_are_not_copied_and_reports_work(tmp_path):
    import json
    import stat
    import subprocess

    from atun.runtime.session import Session
    from atun.security import evidence
    from atun.tools.security_scan import make_security_tools
    secret = "hunter2-very-secret-value"
    rows = [{"RuleID": "generic", "Description": "key", "File": "a.py", "StartLine": 3, "Secret": secret, "Match": "k=" + secret}]
    run = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, json.dumps(rows), "INF done")
    sess = Session(root=tmp_path, mode="auto")
    t = {x.name: x for x in make_security_tools(sess, lambda f: f, have=lambda b: b, run=run)}
    out = t["secret_scan"].invoke({})
    saved = evidence.latest(tmp_path)[0]
    assert "1 high" in out and secret not in saved.read_text() and stat.S_IMODE(saved.stat().st_mode) == 0o600
    t["secret_scan"].invoke({})
    report = t["security_report"]
    assert "0 new, 0 gone" in report.invoke({"action": "compare", "tool_name": "gitleaks"})
    assert "needs" in report.invoke({"action": "finding", "item": "x"})
    report.invoke({"action": "finding", "item": "SQL injection", "severity": "high", "location": "db.py:7", "proof": "p", "counterevidence": "c"})
    report.invoke({"action": "cover", "item": "login route", "status": "ruled_out"})
    assert "NOT tested" in report.invoke({"action": "coverage"})
    path = report.invoke({"action": "sarif"}).split("to ", 1)[1]
    assert {r["message"]["text"] for r in json.loads(open(path).read())["runs"][0]["results"]} == {"key", "SQL injection"}
    sess.plan_only = True
    assert "plan mode" in t["recon"].invoke({"tool_name": "nmap", "target": "10.0.0.5"})


def test_a_running_scanner_shows_output_and_can_be_stopped(tmp_path):
    import sys
    import threading
    import time

    from atun.runtime.session import Session
    from atun.tools.security_scan import _run_live
    sess = Session(root=tmp_path)
    seen = []
    sess.on_progress = lambda ev: (seen.append(ev["line"]), threading.Thread(target=sess.stop_running).start())
    began = time.time()
    code, out = _run_live(sess, [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(60)"], None)
    assert time.time() - began < 20 and code == -1 and seen == ["started"] and "stopped by the user" in out and not sess.foreground


def test_a_stopped_scan_is_not_counted_as_covered(tmp_path):
    from atun.runtime.session import Session
    from atun.security import evidence
    from atun.tools.security_report import make_report_tool
    for code in (0, -1):
        evidence.save(tmp_path, "nmap", ["nmap"], "10.0.0.5", code, "22/tcp open ssh" if code == 0 else "", [])
    report = make_report_tool(Session(root=tmp_path), lambda f: f)
    assert "(INCOMPLETE)" in report.invoke({"action": "coverage"})
    assert "WARNING" in report.invoke({"action": "compare", "tool_name": "nmap"})


def test_caps_and_the_nmap_intrusive_script_allowlist():
    from atun.tools.security_scan import NMAP_SAFE_SCRIPTS, cidr_too_wide, clamp_flags
    assert clamp_flags("-rate 99999 -w list.txt") == "-rate 200 -w list.txt"
    assert clamp_flags("-rate=99999") == "-rate=200"
    assert not cidr_too_wide("10.0.0.5") and cidr_too_wide("10.0.0.0/16") and not cidr_too_wide("10.0.0.0/24")
    assert "all" not in NMAP_SAFE_SCRIPTS and "brute" not in NMAP_SAFE_SCRIPTS and "vuln" in NMAP_SAFE_SCRIPTS


def test_nmap_intrusive_rejects_an_unsafe_script_category(monkeypatch):
    from atun.runtime.session import Session
    from atun.tools.security_scan import make_security_tools
    sess = Session(root=__import__("pathlib").Path("/tmp"), mode="auto")
    sess.last_user_text = "exploit 10.0.0.5"
    from atun.security import pentest
    pentest.confirm_target(sess.root, "10.0.0.5")
    t = {x.name: x for x in make_security_tools(sess, lambda f: f, have=lambda b: False)}
    out = t["exploit"].invoke({"tool_name": "nmap-intrusive", "target": "10.0.0.5", "flags": "brute"})
    assert "REFUSED" in out and "must be one of" in out
    out = t["exploit"].invoke({"tool_name": "nmap-intrusive", "target": "10.0.0.5", "flags": "vuln,safe"})
    assert "REFUSED" not in out
    pentest.revoke_target(sess.root, "10.0.0.5")


def test_sqlmap_risk_above_one_is_refused_by_default(monkeypatch):
    from atun.runtime.session import Session
    from atun.security import pentest
    from atun.tools.security_scan import make_security_tools
    sess = Session(root=__import__("pathlib").Path("/tmp"), mode="auto")
    pentest.confirm_target(sess.root, "10.0.0.5")
    t = {x.name: x for x in make_security_tools(sess, lambda f: f, have=lambda b: False)}
    out = t["exploit"].invoke({"tool_name": "sqlmap", "target": "10.0.0.5", "flags": "--risk 3"})
    assert "REFUSED" in out and "--risk 1" in out
    pentest.revoke_target(sess.root, "10.0.0.5")


def test_a_dismissal_without_evidence_is_refused(tmp_path):
    """'ruled_out' with no note is an opinion, not a result: the ledger refuses it and says why."""
    from atun.tools.security_report import make_report_tool
    report = make_report_tool(Session(root=tmp_path), lambda f: f)
    out = report.invoke({"action": "cover", "item": "login route", "status": "ruled_out"})
    assert "error" in out and "how you checked" in out
    assert "nothing recorded as reviewed" in report.invoke({"action": "coverage"})
    out = report.invoke({"action": "cover", "item": "login route", "status": "ruled_out", "note": "read the handler, input is cast to int"})
    assert "recorded" in out and "read the handler, input is cast to int" in report.invoke({"action": "coverage"})


def test_a_clean_result_needs_no_evidence_but_a_dismissal_does(tmp_path):
    from atun.tools.security_report import make_report_tool
    report = make_report_tool(Session(root=tmp_path), lambda f: f)
    assert "recorded" in report.invoke({"action": "cover", "item": "login route", "status": "no_issue_found"})
    for status in ("not_applicable", "follow_up"):
        assert "error" in report.invoke({"action": "cover", "item": "x", "status": status})


def test_every_playbook_is_a_real_text_and_the_new_ones_are_listed(tmp_path):
    from atun.tools.security_report import PLAYBOOKS, make_report_tool
    report = make_report_tool(Session(root=tmp_path), lambda f: f)
    for name in ("verify", "dismiss", "fix", "diff", "access_control", "injection", "agent_security",
                 "business_logic", "mass_assignment"):
        assert name in PLAYBOOKS and len(PLAYBOOKS[name]) > 200, name
        assert report.invoke({"action": "playbook", "item": name}) == PLAYBOOKS[name]
    assert "access_control" in report.invoke({"action": "playbook", "item": "nope"})
