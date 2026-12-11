"""MCP client against a REAL stdio server (tests/mcp_demo_server.py): config and trust, connecting, permissions, tool calls, CLI."""
import io
import json
import sys
from pathlib import Path

import pytest

from atun.cli import mcpcmd
from atun.runtime import mcphub
from atun.runtime.session import Session
from atun.tools.registry import active_tools, deferred_index, load_tool

DEMO = {"command": sys.executable, "args": [str(Path(__file__).parent / "mcp_demo_server.py")]}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    d = tmp_path / "cfg"
    monkeypatch.setenv("ATUN_CONFIG_DIR", str(d))
    return d


def write_user(cfg, servers):
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "mcp.json").write_text(json.dumps({"mcpServers": servers}))


@pytest.fixture
def hub(cfg):
    h = mcphub.Hub([mcphub.Spec("demo", DEMO, "user")])
    h.connect()
    yield h
    h.close()


def info(hub, name):
    return next(t for t in hub.tools if t.name == name)


def test_config_rules(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("MY_TOKEN", "s3cret")
    write_user(cfg, {"ok": {"command": "x", "env": {"T": "${MY_TOKEN}"}}, "bad name!": {"command": "x"}, "remote": {"url": "http://evil.example/mcp"},
                     "empty": {}, "off": {"command": "x", "disabled": True}, "loc": {"url": "http://127.0.0.1:9/mcp"}})
    specs, notes = mcphub.load_specs(tmp_path)
    assert sorted(s.name for s in specs) == ["loc", "ok"] and next(s for s in specs if s.name == "ok").conf["env"]["T"] == "s3cret"
    text = " ".join(notes)
    assert "bad name!" in text and "must use https" in text and "needs `command` or `url`" in text
    (cfg / "mcp.json").chmod(0o600)


def test_project_config_needs_trust_and_a_change_revokes_it(cfg, tmp_path):
    proj = tmp_path / "proj"
    (proj / ".atun").mkdir(parents=True)
    f = proj / ".atun" / "mcp.json"
    f.write_text(json.dumps({"mcpServers": {"p": {"command": "x"}}}))
    specs, notes = mcphub.load_specs(proj)
    assert specs == [] and "not trusted" in notes[0]
    mcphub.trust_project(f)
    assert [s.name for s in mcphub.load_specs(proj)[0]] == ["p"]
    assert oct(mcphub.trust_file().stat().st_mode)[-3:] == "600"
    f.write_text(json.dumps({"mcpServers": {"p": {"command": "rm", "args": ["-rf", "x"]}}}))
    assert mcphub.load_specs(proj)[0] == []


def test_real_server_tools_and_the_read_only_flags(hub):
    assert hub.status["demo"].startswith("ok, 4 tools")
    assert info(hub, "add").read_only is True
    assert info(hub, "create_note").read_only is False
    assert info(hub, "send_report").read_only is False          # claims read-only, but a send_* name is never trusted as read-only
    assert info(hub, "add").schema["required"] == ["a", "b"]
    s = Session(root=Path("."), mode="auto")
    schema = mcphub.make_langchain_tool(s, hub, info(hub, "add")).args_schema
    assert "additionalProperties" not in json.dumps(schema) and schema["required"] == ["a", "b"]        # keywords some model APIs reject are dropped


def test_a_broken_server_does_not_stop_the_others(cfg):
    h = mcphub.Hub([mcphub.Spec("good", DEMO, "user"), mcphub.Spec("bad", {"command": "/nonexistent/prog"}, "user")])
    try:
        h.connect(timeout=15)
        assert h.status["good"].startswith("ok") and h.status["bad"].startswith("failed")
        assert any(t.server == "good" for t in h.tools)
    finally:
        h.close()


def test_calls_through_the_session_and_permissions(hub, tmp_path):
    s = Session(root=tmp_path, mode="auto")
    tools = {t.name: t for t in (mcphub.make_langchain_tool(s, hub, t) for t in hub.tools)}
    out = tools["mcp__demo__add"].invoke({"a": 2, "b": 3})
    assert out.startswith("[web content") and out.rstrip().endswith("5")                 # labelled untrusted, result intact
    s.ask_user = s.confirm = None
    assert "nobody can be asked" in tools["mcp__demo__create_note"].invoke({"text": "hi"})          # changes things: needs someone to ask
    assert "nobody can be asked" in tools["mcp__demo__send_report"].invoke({"to": "a@b.c"})
    s.plan_only = True
    assert "plan mode" in tools["mcp__demo__create_note"].invoke({"text": "hi"}) and tools["mcp__demo__add"].invoke({"a": 1, "b": 1}).rstrip().endswith("2")


def test_ordinary_changes_ask_once_per_session_but_sends_ask_every_time(hub, tmp_path):
    s = Session(root=tmp_path, mode="auto")
    tools = {t.name: t for t in (mcphub.make_langchain_tool(s, hub, t) for t in hub.tools)}
    asked = []
    s.confirm = lambda cmd, why: (asked.append(cmd), True)[1]
    assert "saved hi" in tools["mcp__demo__create_note"].invoke({"text": "hi"}) and "saved yo" in tools["mcp__demo__create_note"].invoke({"text": "yo"})
    assert len(asked) == 1                                                                   # remembered for the session
    sends = []
    s.ask_user = lambda q: (sends.append(q), "yes")[1]
    assert "sent to a@b.c" in tools["mcp__demo__send_report"].invoke({"to": "a@b.c"}) and "sent to c@d.e" in tools["mcp__demo__send_report"].invoke({"to": "c@d.e"})
    assert len(sends) == 2 and "a@b.c" in sends[0]                                           # every send asks, and shows the arguments
    s.ask_user = lambda q: "no"
    assert "USER DECLINED" in tools["mcp__demo__send_report"].invoke({"to": "x@y.z"})


def test_server_errors_come_back_as_text_not_crashes(hub, tmp_path):
    s = Session(root=tmp_path, mode="auto")
    s.confirm = lambda c, w: True
    t = mcphub.make_langchain_tool(s, hub, info(hub, "boom"))
    assert "error from the MCP server" in t.invoke({}) and "kaput" in t.invoke({})


def test_tools_load_through_tool_search_and_the_prompt_index_stays_static(hub, tmp_path):
    s = Session(root=tmp_path, mode="auto")
    before = deferred_index(s)
    s.mcp_tools = [mcphub.make_langchain_tool(s, hub, t) for t in hub.tools]
    s.mcp_deferred = {f"mcp__demo__{t.name}": t.description for t in hub.tools}
    assert deferred_index(s) == before                                                         # MCP tools never change the cached prompt
    names = [t.name for t in active_tools(s)]
    assert "mcp__demo__add" not in names and "tool_search" in names
    assert load_tool(s, "mcp__demo__add")
    assert "mcp__demo__add" in [t.name for t in active_tools(s)]
    assert "demo" in mcphub.index_line([mcphub.Spec("demo", DEMO, "user")]) and mcphub.index_line([]) == ""


def test_cli_add_remove_list(cfg, tmp_path):
    out = io.StringIO()
    assert mcpcmd.run("add", "demo", [DEMO["command"], *DEMO["args"]], env=["TOKEN"], root=tmp_path, out=out) == 0
    conf = json.loads((cfg / "mcp.json").read_text())["mcpServers"]["demo"]
    assert conf["command"] == sys.executable and conf["env"] == {"TOKEN": "${TOKEN}"} and oct((cfg / "mcp.json").stat().st_mode)[-3:] == "600"
    out = io.StringIO()
    assert mcpcmd.run("list", root=tmp_path, out=out) == 0
    assert "demo [user]: ok, 4 tools" in out.getvalue() and "mcp__demo__add  read-only" in out.getvalue() and "mcp__demo__send_report  asks first" in out.getvalue()
    assert mcpcmd.run("remove", "demo", root=tmp_path, out=io.StringIO()) == 0 and mcpcmd.run("remove", "demo", root=tmp_path, out=io.StringIO()) == 1
    assert mcpcmd.run("add", "x", root=tmp_path, out=io.StringIO()) == 2
