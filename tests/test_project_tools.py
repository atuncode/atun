import json
import socket
import sys

import pytest

from atun.core.agent import ProjectAgent
from atun.runtime.session import Session
from atun.security.audit import audit_dir
from atun.tools.planning import render_todos
from atun.tools.registry import make_tools


def T(s):
    return {t.name: t for t in make_tools(s)}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    return d


def test_background_server_end_to_end(proj):
    s = Session(root=proj, mode="auto")
    t = T(s)
    port = free_port()
    (proj / "index.html").write_text("<h1>hello atun</h1>")
    try:
        out = t["bg_start"].invoke({"command": f"{sys.executable} -m http.server {port} --bind 127.0.0.1",
                                    "name": "web", "wait_port": port})
        assert "READY" in out
        resp = t["http_check"].invoke({"url": f"http://127.0.0.1:{port}/index.html"})
        assert resp.startswith("HTTP 200") and "hello atun" in resp
        assert "running" in t["bg_status"].invoke({})
        assert "GET /index.html" in t["bg_logs"].invoke({"name": "web", "grep": "index"})
    finally:
        assert "stopped" in t["bg_stop"].invoke({"name": "web"})
    assert "request failed" in t["http_check"].invoke({"url": f"http://127.0.0.1:{port}/"})


def test_background_crash_is_reported(proj):
    s = Session(root=proj, mode="auto")
    (proj / "app.py").write_text("raise SystemExit('config missing')\n")
    out = T(s)["bg_start"].invoke({"command": f"{sys.executable} app.py", "name": "app"})
    assert "EXITED" in out and "config missing" in out


def test_http_check_is_local_only(proj):
    out = T(Session(root=proj))["http_check"].invoke({"url": "http://example.com/"})
    assert "only allows local" in out


def test_bg_start_gated_like_shell(proj):
    asked = []
    manual = Session(root=proj, mode="manual", confirm=lambda c, r: asked.append(c) or False)
    assert "USER DECLINED" in T(manual)["bg_start"].invoke({"command": "python -m http.server 9"})
    assert asked and not manual.procs.procs
    plan = Session(root=proj, mode="auto", plan_only=True)
    assert "plan mode" in T(plan)["bg_start"].invoke({"command": "python -m http.server 9"})
    deny = Session(root=proj, mode="auto")
    assert "DENIED" in T(deny)["bg_start"].invoke({"command": "sudo python -m http.server 80"})


def test_todo_write_parses_and_renders(proj):
    s = Session(root=proj)
    T(s)["todo_write"].invoke({"tasks": "- [x] scaffold\n- [~] api\n2) [ ] tests\n- [!] deploy\nnoise"})
    assert [x["status"] for x in s.todos] == ["done", "doing", "pending", "failed"]
    r = render_todos(s.todos)
    assert "1. [x] scaffold" in r and "4. [!] deploy" in r
    assert "error" in T(s)["todo_write"].invoke({"tasks": "nothing here"})


def test_git_dir_is_protected(proj):
    (proj / ".git").mkdir()
    s = Session(root=proj, mode="auto")
    out = T(s)["write_file"].invoke({"path": ".git/hooks/pre-commit", "content": "x"})
    assert "protected" in out and not (proj / ".git" / "hooks").exists()


def test_redacted_placeholder_never_written_back(proj):
    (proj / ".env").write_text("API_KEY=abcdefghijklmnop1234\nDEBUG=1\n")
    s = Session(root=proj, mode="auto")
    shown = T(s)["read_file"].invoke({"path": ".env"})
    assert "abcdefghijklmnop1234" not in shown and "REDACTED" in shown and "redacted" in shown.lower()
    out = T(s)["write_file"].invoke({"path": ".env", "content": "API_KEY=[REDACTED]\nDEBUG=0\n"})
    assert "DENIED" in out and "abcdefghijklmnop1234" in (proj / ".env").read_text()
    # a surgical edit of a non-secret line still works
    T(s)["replace_lines"].invoke({"path": ".env", "start_line": 2, "end_line": 2, "new": "DEBUG=0"})
    assert (proj / ".env").read_text() == "API_KEY=abcdefghijklmnop1234\nDEBUG=0\n"


def test_shell_output_is_redacted(proj):
    s = Session(root=proj, mode="auto")
    out = T(s)["run_shell"].invoke({"command": "echo AKIAIOSFODNN7EXAMPLE"})
    assert "AKIAIOSFODNN7EXAMPLE" not in out and "REDACTED" in out


def test_audit_trail_records_actions(proj):
    s = Session(root=proj, mode="auto")
    t = T(s)
    t["write_file"].invoke({"path": "a.txt", "content": "x"})
    t["run_shell"].invoke({"command": "echo hi"})
    t["run_shell"].invoke({"command": "sudo ls"})
    recs = [json.loads(l) for f in audit_dir().glob("audit-*.jsonl") for l in f.read_text().splitlines()]
    events = [r["event"] for r in recs]
    assert {"edit", "shell", "shell.denied"} <= set(events)
    assert all(r["session"] == s.session_id for r in recs)


class Scripted(ProjectAgent):
    def __init__(self, sess, steps):
        super().__init__(sess)
        self.steps, self.prompts = list(steps), []

    def ask(self, text, on_event=None):
        self.prompts.append(text)
        if self.steps:
            self.steps.pop(0)(self.sess)
        return "ok"


def test_plan_then_build_runs_every_task_with_tests(proj):
    s = Session(root=proj, mode="auto")

    def plan(sess):
        T(sess)["todo_write"].invoke({"tasks": "- [ ] add math\n- [ ] add greet"})

    def math(sess):
        (proj / "m.py").write_text("def add(a, b):\n    return a + b\n")
        (proj / "test_m.py").write_text("from m import add\ndef test_add():\n    assert add(1, 2) == 3\n")

    def greet(sess):
        (proj / "g.py").write_text("def hi():\n    return 'hi'\n")
        (proj / "test_g.py").write_text("from g import hi\ndef test_hi():\n    assert hi() == 'hi'\n")

    a = Scripted(s, [plan, math, greet])
    todos = a.plan_build("tiny lib")
    assert [x["text"] for x in todos] == ["add math", "add greet"]
    r = a.run_build("tiny lib")
    assert r["success"] and r["completed"] == 2 and all(x["status"] == "done" for x in s.todos)
    assert "Current task 1/2: add math" in a.prompts[1] and "Current task 2/2: add greet" in a.prompts[2]


def test_build_stops_at_first_task_that_cannot_pass(proj):
    s = Session(root=proj, mode="auto")
    s.todos[:] = [{"text": "broken feature", "status": "pending"}, {"text": "never reached", "status": "pending"}]
    (proj / "test_x.py").write_text("def test_x():\n    assert False\n")
    a = Scripted(s, [])
    r = a.run_build("spec", fix_iters=3)
    assert not r["success"] and r["failed"] == "broken feature" and "no progress" in r["reason"]
    assert [x["status"] for x in s.todos] == ["failed", "pending"]


def test_run_build_always_stops_background_processes(proj):
    s = Session(root=proj, mode="auto")
    s.todos[:] = [{"text": "serve", "status": "pending"}]
    port = free_port()

    def start_server(sess):
        T(sess)["bg_start"].invoke({"command": f"{sys.executable} -m http.server {port} --bind 127.0.0.1",
                                    "name": "w", "wait_port": port})

    Scripted(s, [start_server]).run_build("spec")
    assert not s.procs.wait_port(port, 1)             # cleaned up even though the "model" forgot bg_stop
