import json
import socket
import sys
import time

import pytest

from atun.runtime.procs import ProcessManager
from atun.security.audit import audit, audit_dir
from atun.security.redact import is_secret_file, redact


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("raw,leak", [
    ("key AKIAIOSFODNN7EXAMPLE here", "AKIAIOSFODNN7EXAMPLE"),
    ("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("password=hunter2hunter2", "hunter2hunter2"),
    ('{"private_key": "-----BEGIN PRIVATE KEY-----\\nabc\\n-----END PRIVATE KEY-----"}', "BEGIN PRIVATE"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789", "abcdefghijklmnop"),
    ("postgres://admin:s3cr3tpass@db.internal:5432/x", "s3cr3tpass"),
    ("token ghp_abcdefghijklmnopqrstuvwxyz0123456789", "ghp_abcdef"),
])
def test_redaction(raw, leak):
    out = redact(raw)
    assert leak not in out and "REDACTED" in out


def test_redaction_keeps_normal_text():
    assert redact("def get_token(x): return x\nprint('hello')") == "def get_token(x): return x\nprint('hello')"


def test_secret_files():
    assert is_secret_file(".env") and is_secret_file("a/b/.env.production") and is_secret_file("k/server.pem")
    assert not is_secret_file("src/main.py") and not is_secret_file("environment.md")


def test_audit_writes_redacted_jsonl(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_STATE_DIR", str(tmp_path))
    audit("s1", "shell", command="curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789' x", exit=0)
    rec = json.loads(next(audit_dir().glob("audit-*.jsonl")).read_text().splitlines()[0])
    assert rec["event"] == "shell" and rec["exit"] == 0 and "abcdefghijklmnop" not in rec["command"]


def test_audit_can_be_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ATUN_AUDIT", "false")
    audit("s", "x")
    assert not (tmp_path / "audit").exists()


def test_process_lifecycle_server_logs_and_stop(tmp_path):
    pm = ProcessManager(tmp_path / "logs")
    port = free_port()
    bp = pm.start("web", f"{sys.executable} -m http.server {port} --bind 127.0.0.1", tmp_path)
    try:
        assert pm.wait_port(port, 15, "web")
        import urllib.request
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).status == 200
        time.sleep(0.3)
        assert "GET / " in pm.tail("web") and "running" in pm.tail("web")
        assert pm.status()[0]["running"]
        with pytest.raises(ValueError):
            pm.start("web", "sleep 1", tmp_path)          # duplicate name while running
    finally:
        assert "stopped" in pm.stop("web")
    assert bp.returncode is not None and not pm.wait_port(port, 1)


def test_process_crash_is_visible_in_logs(tmp_path):
    pm = ProcessManager(tmp_path / "logs")
    pm.start("bad", f"{sys.executable} -c \"raise RuntimeError('boom')\"", tmp_path)
    time.sleep(1)
    out = pm.tail("bad")
    assert "EXITED with code 1" in out and "RuntimeError: boom" in out
    assert not pm.wait_port(free_port(), 1, "bad")


def test_stop_all_kills_children(tmp_path):
    pm = ProcessManager(tmp_path / "logs")
    port = free_port()
    pm.start("a", f"{sys.executable} -m http.server {port} --bind 127.0.0.1", tmp_path)
    assert pm.wait_port(port, 15)
    pm.stop_all()
    assert not pm.wait_port(port, 1)
