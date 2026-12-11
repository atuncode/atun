"""The network server, for real: uvicorn on a local port, an MCP client over HTTP. Auth, scopes, project jail, lockout, size cap, audit log."""
import asyncio
import json
import threading
import time

import httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.exceptions import ToolError

from atun.server import remote, tokens


@pytest.fixture(autouse=True)
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_CONFIG_DIR", str(tmp_path / "cfg"))


# ------------------------------------------------------------------ token store
def test_tokens_are_random_hashed_scoped_and_private(tmp_path):
    t = tokens.create("laptop", ["read"])
    assert t.startswith("atun_") and len(t) > 40
    raw = tokens.tokens_file().read_text()
    assert t not in raw and "sha256" in raw and oct(tokens.tokens_file().stat().st_mode)[-3:] == "600"       # only the hash is stored
    assert tokens.verify(t)[:2] == ("laptop", ["read"])
    assert tokens.verify(t + "x") is None and tokens.verify("atun_" + "A" * 43) is None and tokens.verify("") is None and tokens.verify("x" * 500) is None
    with pytest.raises(ValueError, match="exists"):
        tokens.create("laptop", ["read"])
    for bad_name, bad_scope in (("a b", ["read"]), ("", ["read"]), ("../x", ["read"]), ("ok", []), ("ok", ["root"])):
        with pytest.raises(ValueError):
            tokens.create(bad_name, bad_scope)
    assert tokens.revoke("laptop") and tokens.verify(t) is None and not tokens.revoke("laptop")


def test_expired_tokens_are_refused():
    t = tokens.create("old", ["read"], days=1)
    data = json.loads(tokens.tokens_file().read_text())
    data["old"]["expires"] = int(time.time()) - 5
    tokens.tokens_file().write_text(json.dumps(data))
    assert tokens.verify(t) is None


def test_with_no_tokens_it_starts_but_rejects_everything_until_the_first_one_exists(tmp_path):
    (tmp_path / "ws").mkdir()
    app = remote.build_app(tmp_path / "ws", False)                 # no token yet: starts anyway
    with Live(app) as s:
        post = lambda tok: httpx.post(s.url + "/mcp", headers={"Authorization": f"Bearer {tok}"}, json={}).status_code
        assert post("atun_" + "A" * 43) == 401 and httpx.post(s.url + "/mcp", json={}).status_code == 401      # nobody can get in
        assert httpx.get(s.url + "/healthz").text == "ok"                                                      # but the container is healthy
        good = tokens.create("first", ["read"])                    # created while it is running: no restart needed
        assert post(good) != 401


# ------------------------------------------------------------------ a live server
class Live:
    def __init__(self, app):
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                break
            time.sleep(0.05)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    def __exit__(self, *a):
        self.server.should_exit = True
        self.thread.join(5)


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "ws" / "alpha").mkdir(parents=True)
    (tmp_path / "ws" / "beta").mkdir()
    (tmp_path / "secret.txt").write_text("outside")
    (tmp_path / "ws" / "escape").symlink_to(tmp_path)
    return tmp_path / "ws"


def start(ws, allow_exec=False, **kw):
    calls = []
    app = remote.build_app(ws, allow_exec, ask=lambda task, path, edit, session="", owner="": (calls.append((task, path.name, edit, session, owner)), {"answer": f"answer for {path.name}", "session": session or "0123abcd"})[1],
                           run_code=lambda code, lang, stdin: {"stdout": "ran", "code": code}, run_task=lambda *a: {"ok": True}, **kw)
    return Live(app), calls


def call(url, token, tool, args=None):
    async def go():
        async with Client(url + "/mcp", auth=token) as c:
            return await c.call_tool(tool, args or {})
    return asyncio.run(go())


def test_no_token_or_a_wrong_token_never_gets_in(ws):
    tokens.create("t", ["read"])
    live, _ = start(ws)
    with live as s:
        for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer atun_" + "A" * 43}, {"Authorization": "Basic dDp0"}):
            r = httpx.post(s.url + "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r.status_code == 401, headers
        assert httpx.get(s.url + "/healthz").text == "ok"                     # the one open path says nothing else
        assert httpx.get(s.url + "/healthz").headers["cache-control"] == "no-store"


def test_read_scope_can_ask_but_never_edit_and_cannot_leave_the_workspace(ws):
    read = tokens.create("reader", ["read"])
    live, calls = start(ws)
    with live as s:
        assert sorted(call(s.url, read, "list_projects").data) == ["alpha", "beta"]          # the symlink that leaves the workspace is not even listed
        assert call(s.url, read, "project_agent", {"task": "what is this?", "project": "alpha"}).data == {"answer": "answer for alpha", "session": "0123abcd"}
        assert calls == [("what is this?", "alpha", False, "", "reader")]                  # the server, not the client, says who is asking
        for bad in ("../", "/etc", "~", "..", "alpha/../../secret.txt", "escape", "nope", "alpha\x00"):
            with pytest.raises(ToolError):
                call(s.url, read, "project_agent", {"task": "x", "project": bad})
        with pytest.raises(ToolError, match="no 'exec' scope"):
            call(s.url, read, "project_agent", {"task": "x", "project": "alpha", "edit": True})
        assert all(c[2] is False for c in calls)


def test_exec_needs_the_scope_and_the_server_switch(ws):
    both = tokens.create("both", ["read", "exec"])
    live, calls = start(ws, allow_exec=False)
    with live as s:                                                            # server switch off: even an exec token cannot edit or run code
        with pytest.raises(ToolError, match="disabled on this server"):
            call(s.url, both, "project_agent", {"task": "x", "project": "alpha", "edit": True})
        with pytest.raises(ToolError):
            call(s.url, both, "run_code_tool", {"code": "print(1)"})           # the tool does not even exist
    live, calls = start(ws, allow_exec=True)
    reader = tokens.create("reader", ["read"])
    with live as s:
        assert call(s.url, both, "project_agent", {"task": "fix", "project": "beta", "edit": True}).data["answer"] == "answer for beta" and calls[-1][2] is True
        assert call(s.url, both, "run_code_tool", {"code": "print(1)"}).data["stdout"] == "ran"
        with pytest.raises(ToolError, match="no 'exec' scope"):
            call(s.url, reader, "run_code_tool", {"code": "print(1)"})


def test_repeated_failures_lock_the_ip_out_even_for_a_valid_token(ws):
    good = tokens.create("t", ["read"])
    app = remote.build_app(ws, False)
    app.limit = 3
    with Live(app) as s:
        for _ in range(3):
            assert httpx.post(s.url + "/mcp", headers={"Authorization": "Bearer bad"}, json={}).status_code == 401
        r = httpx.post(s.url + "/mcp", headers={"Authorization": f"Bearer {good}"}, json={})
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
        assert httpx.get(s.url + "/healthz").text == "ok"                      # health stays up for the load balancer


def test_oversized_bodies_are_refused(ws):
    tokens.create("t", ["read"])
    with Live(remote.build_app(ws, False)) as s:
        r = httpx.post(s.url + "/mcp", content=b"x" * (remote.MAX_BODY + 10), headers={"Authorization": "Bearer atun_x"})
        assert r.status_code == 413


def test_audit_log_names_the_caller_and_never_prints_a_token(ws, capfd):
    tok = tokens.create("auditme", ["read"])
    live, _ = start(ws)
    with live as s:
        call(s.url, tok, "project_agent", {"task": "secret question", "project": "alpha"})
        httpx.post(s.url + "/mcp", headers={"Authorization": "Bearer wrongtoken123"}, json={})
    err = capfd.readouterr().err
    assert '"caller": "auditme"' in err and '"tool": "project_agent"' in err and '"event": "auth_failed"' in err
    assert tok not in err and "wrongtoken123" not in err and "secret question" not in err        # no secrets, and not even the prompt text


def test_sessions_are_owned_by_their_creator_and_ids_are_validated(ws, tmp_path, monkeypatch):
    from atun.core import sessions
    monkeypatch.setenv("ATUN_STATE_DIR", str(tmp_path / "state"))
    a, b = tokens.create("alice", ["read"]), tokens.create("bob", ["read"])
    sessions.sessions_dir().mkdir(parents=True)
    path = (ws / "alpha").resolve()
    for sid, owner, root in (("aaaa1111", "alice", path), ("bbbb2222", "bob", path), ("cccc3333", "alice", (ws / "beta").resolve())):
        (sessions.sessions_dir() / f"{sid}.json").write_text(json.dumps({"version": 1, "id": sid, "root": str(root), "title": f"t-{sid}", "owner": owner, "updated": {"aaaa1111": 3, "bbbb2222": 2, "cccc3333": 1}[sid],
                                                                         "turns": 2, "model": "m", "messages": []}))
    live, calls = start(ws)
    with live as s:
        assert [x["id"] for x in call(s.url, a, "list_sessions").data] == ["aaaa1111", "cccc3333"]            # only alice's own, never bob's
        assert [x["id"] for x in call(s.url, a, "list_sessions", {"project": "alpha"}).data] == ["aaaa1111"]
        assert call(s.url, a, "project_agent", {"task": "continue", "project": "alpha", "session": "aaaa1111"}).data["session"] == "aaaa1111"
        for sid, who, proj in (("bbbb2222", a, "alpha"), ("aaaa1111", b, "alpha"), ("aaaa1111", a, "beta"), ("../../etc/passwd", a, "alpha"), ("zzzz9999", a, "alpha"), ("AAAA1111", a, "alpha")):
            with pytest.raises(ToolError, match="unknown session"):
                call(s.url, who, "project_agent", {"task": "x", "project": proj, "session": sid})              # same message: no probing for ids


def test_plain_http_is_refused_when_https_is_required_and_the_proxy_header_unlocks_it(ws):
    tokens.create("t", ["read"])
    with Live(remote.build_app(ws, False, require_https=True)) as s:
        post = lambda h: httpx.post(s.url + "/mcp", headers=h, json={})
        r = post({})
        assert r.status_code == 403 and "https required" in r.text                                 # direct, unencrypted: refused before any token is looked at
        assert post({"Authorization": "Bearer atun_x"}).status_code == 403
        assert post({"x-forwarded-proto": "https"}).status_code == 401                             # via the TLS proxy: now it is the normal auth check
        assert post({"x-forwarded-proto": "http"}).status_code == 403
        assert httpx.get(s.url + "/healthz").text == "ok"                                          # the container health check works on plain loopback
        for _ in range(8):
            post({})                                                                               # refused-as-plain requests never count as password guesses
        assert post({"x-forwarded-proto": "https"}).status_code == 401


def test_a_client_cannot_spoof_its_address_to_dodge_the_lockout(ws):
    tokens.create("t", ["read"])
    app = remote.build_app(ws, False)
    app.limit = 2
    with Live(app) as s:
        hdr = lambda xff: {"Authorization": "Bearer bad", "x-forwarded-for": xff}      # nginx APPENDS the real address: "<what the client wrote>, <real>"
        for fake in ("1.1.1.1", "2.2.2.2"):
            assert httpx.post(s.url + "/mcp", headers=hdr(f"{fake}, 9.9.9.9"), json={}).status_code == 401
        assert httpx.post(s.url + "/mcp", headers=hdr("3.3.3.3, 9.9.9.9"), json={}).status_code == 429       # still 9.9.9.9: the left side is the client's lie
        assert httpx.post(s.url + "/mcp", headers=hdr("9.9.9.9, 8.8.8.8"), json={}).status_code == 401        # a different real address is not locked
        assert "9.9.9.9" in app.locked and "3.3.3.3" not in app.locked and "1.1.1.1" not in app.locked


# ------------------------------------------------------------------ the model endpoint (/ollama/), against a fake Ollama
class FakeOllama:
    """Records what reaches the model server; streams NDJSON like Ollama does."""

    def __init__(self):
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse, StreamingResponse
        from starlette.routing import Route
        self.seen = []

        async def chat(request):
            body = await request.json()
            self.seen.append(("chat", body))

            async def lines():
                for w in ("Hel", "lo"):
                    yield (json.dumps({"model": body["model"], "created_at": "2026-01-01T00:00:00Z", "message": {"role": "assistant", "content": w}, "done": False}) + "\n").encode()
                yield (json.dumps({"model": body["model"], "created_at": "2026-01-01T00:00:00Z", "message": {"role": "assistant", "content": ""},
                                   "done": True, "done_reason": "stop", "eval_count": 2, "prompt_eval_count": 3}) + "\n").encode()
            return StreamingResponse(lines(), media_type="application/x-ndjson")

        async def tags(request):
            return JSONResponse({"models": [{"name": "atun-qwen3.8:latest", "model": "atun-qwen3.8:latest"}, {"name": "secret-other:7b", "model": "secret-other:7b"}]})

        async def pull(request):
            self.seen.append(("pull", None))
            return JSONResponse({"status": "pulled"})
        self.app = Starlette(routes=[Route("/api/chat", chat, methods=["POST"]), Route("/api/tags", tags), Route("/api/pull", pull, methods=["POST"])])


@pytest.fixture
def model_server(ws):
    fake = FakeOllama()
    with Live(fake.app) as up:
        app = remote.build_app(ws, False, ollama_url=up.url, models=["atun-qwen3.8"], max_ctx=8192, keep_alive="10m")
        with Live(app) as s:
            yield s, fake


def chat_body(**kw):
    return {"model": "atun-qwen3.8", "messages": [{"role": "user", "content": "PRIVATE PROMPT TEXT"}], **kw}


def test_model_endpoint_needs_a_token_with_the_model_scope(model_server):
    s, fake = model_server
    only_read, model = tokens.create("reader", ["read"]), tokens.create("modeluser", ["model"])
    url = s.url + "/ollama/api/chat"
    assert httpx.post(url, json=chat_body()).status_code == 401
    assert httpx.post(url, json=chat_body(), headers={"Authorization": "Bearer atun_" + "A" * 43}).status_code == 401
    assert httpx.post(url, json=chat_body(), headers={"Authorization": f"Bearer {only_read}"}).status_code == 403          # other scopes do not open the model
    assert not fake.seen
    r = httpx.post(url, json=chat_body(), headers={"Authorization": f"Bearer {model}"})
    assert r.status_code == 200 and [json.loads(x)["message"]["content"] for x in r.text.splitlines()] == ["Hel", "lo", ""]       # streamed NDJSON passes through
    with pytest.raises(ToolError, match="no 'read' scope"):                                                                     # and the model token cannot use the agent tools
        call(s.url, model, "list_projects")


def test_model_endpoint_only_allows_chat_style_calls_on_the_listed_model(model_server):
    s, fake = model_server
    tok = tokens.create("m", ["model"])
    h = {"Authorization": f"Bearer {tok}"}
    for method, path in (("POST", "api/pull"), ("POST", "api/create"), ("DELETE", "api/delete"), ("POST", "api/copy"), ("POST", "api/push"), ("GET", "api/ps"), ("GET", "x")):
        assert httpx.request(method, f"{s.url}/ollama/{path}", headers=h, json={"model": "atun-qwen3.8"}).status_code in (404, 405), path
    assert ("pull", None) not in fake.seen                                                                                      # never reached the model server
    assert httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body(model="secret-other:7b")).status_code == 404
    assert httpx.post(s.url + "/ollama/api/chat", headers=h, content=b"not json").status_code == 400
    tags = httpx.get(s.url + "/ollama/api/tags", headers=h).json()["models"]
    assert [m["name"] for m in tags] == ["atun-qwen3.8:latest"]                                                                # other models are not even listed


def test_model_endpoint_caps_context_reply_and_keep_alive(model_server):
    s, fake = model_server
    h = {"Authorization": f"Bearer {tokens.create('m', ['model'])}"}
    httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body(options={"num_ctx": 999999, "num_predict": 10**9, "temperature": 0.3}, keep_alive=-1))
    sent = fake.seen[-1][1]
    assert sent["options"] == {"num_ctx": 8192, "num_predict": 8192, "temperature": 0.3} and sent["keep_alive"] == "10m"       # the server decides, the client cannot evict or overload
    httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body())
    assert fake.seen[-1][1]["options"]["num_ctx"] == 8192                                                                       # absent: the server's window


def test_model_endpoint_accepts_long_chats_but_still_has_a_limit_and_logs_no_prompt(model_server, capfd):
    s, fake = model_server
    h = {"Authorization": f"Bearer {tokens.create('m', ['model'])}"}
    big = "x" * 3_000_000                                                                                                      # far over the 1 MB MCP limit
    assert httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body(messages=[{"role": "user", "content": big}]), timeout=30).status_code == 200
    assert httpx.post(s.url + "/ollama/api/chat", headers=h, content=b"x" * (remote.MAX_MODEL_BODY + 10), timeout=30).status_code == 413
    assert httpx.post(s.url + "/mcp", headers=h, content=b"x" * (remote.MAX_BODY + 10)).status_code == 413                    # the MCP path keeps its small limit
    httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body())
    err = capfd.readouterr().err
    assert '"tool": "model:api/chat"' in err and '"caller": "m"' in err and "PRIVATE PROMPT TEXT" not in err


def test_wrong_tokens_on_the_model_endpoint_count_towards_the_lockout(ws):
    tokens.create("t", ["model"])
    app = remote.build_app(ws, False, models=["atun-qwen3.8"])
    app.limit = 3
    with Live(app) as s:
        for _ in range(3):
            assert httpx.post(s.url + "/ollama/api/chat", json=chat_body(), headers={"Authorization": "Bearer bad"}).status_code == 401
        assert httpx.post(s.url + "/ollama/api/chat", json=chat_body(), headers={"Authorization": "Bearer bad"}).status_code == 429


def test_requests_without_any_token_never_lock_anyone_out_but_wrong_tokens_do(ws):
    good = tokens.create("t", ["read"])
    app = remote.build_app(ws, False, models=["atun-qwen3.8"])
    app.limit = 3
    with Live(app) as s:
        for path in ("/mcp", "/ollama/api/tags", "/mcp", "/ollama/api/pull", "/mcp", "/mcp", "/ollama/api/tags"):          # probes, health checks, curiosity
            assert httpx.post(s.url + path, json={}).status_code == 401
        assert not app.locked                                                                                           # 7 unauthenticated 401s: nobody is locked out
        assert httpx.post(s.url + "/mcp", json={}, headers={"Authorization": f"Bearer {good}"}).status_code != 401     # the real user still gets in
        for _ in range(3):
            assert httpx.post(s.url + "/mcp", json={}, headers={"Authorization": "Bearer atun_wrong"}).status_code == 401
        assert httpx.post(s.url + "/mcp", json={}, headers={"Authorization": f"Bearer {good}"}).status_code == 429     # guessing tokens still locks the address



def test_a_client_asking_for_no_limit_gets_the_server_maximum_never_an_endless_reply(model_server):
    """The atun client sends num_predict=-1 (no cap on your own model): it must become the server's maximum, not pass through unbounded."""
    s, fake = model_server
    h = {"Authorization": f"Bearer {tokens.create('m', ['model'])}"}
    for asked in (-1, -2, 0, None):
        opts = {} if asked is None else {"num_predict": asked}
        httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body(options=opts))
        assert fake.seen[-1][1]["options"]["num_predict"] == 8192, asked          # the context window of this fixture
    httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body(options={"num_predict": 5000}))
    assert fake.seen[-1][1]["options"]["num_predict"] == 5000                      # a smaller request is respected
    httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body(options={"num_predict": 10**9}))
    assert fake.seen[-1][1]["options"]["num_predict"] == 8192


def test_max_predict_is_configurable_and_a_hard_limit(ws):
    fake = FakeOllama()
    with Live(fake.app) as up:
        app = remote.build_app(ws, False, ollama_url=up.url, models=["atun-qwen3.8"], max_ctx=32768, keep_alive="10m", max_predict=3000)
        with Live(app) as s:
            h = {"Authorization": f"Bearer {tokens.create('m2', ['model'])}"}
            for asked in (-1, 20000):
                httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body(options={"num_predict": asked}))
                assert fake.seen[-1][1]["options"]["num_predict"] == 3000


# ---- the model is loaded at startup and kept loaded --------------------------------------------------------------
class _Resp:
    def __init__(self, data=None, status=200):
        self._d, self.status_code = data or {}, status

    def json(self):
        return self._d


def _run_keep_loaded(running_per_round, post_status=200, ctx=8192, rounds=None, get_error=None):
    """Drive remote.keep_loaded with fake Ollama calls; returns (posts, log events)."""
    import threading
    stop = threading.Event()
    posts, events = [], []
    seq = list(running_per_round)
    n = {"i": 0}

    def get(url, timeout=0):
        n["i"] += 1
        if n["i"] >= (rounds or len(seq)):
            stop.set()
        if get_error:
            raise get_error
        return _Resp({"models": seq[min(n["i"] - 1, len(seq) - 1)]})

    def post(url, json=None, timeout=0):
        posts.append((url, json))
        return _Resp(status=post_status)
    remote.keep_loaded("http://ollama:11434", "atun-qwen3.8", ctx, "24h", interval=0.0, stop=stop, get=get, post=post, log=lambda **kw: events.append(kw))
    return posts, events


def test_the_model_is_loaded_at_startup_with_the_servers_window_and_keep_alive():
    posts, events = _run_keep_loaded([[]], rounds=1)
    assert len(posts) == 1 and posts[0][0].endswith("/api/generate")
    body = posts[0][1]
    assert body["model"] == "atun-qwen3.8" and body["prompt"] == "" and body["keep_alive"] == "24h" and body["options"] == {"num_ctx": 8192} and body["stream"] is False
    assert events[0]["event"] == "model_loaded" and events[0]["num_ctx"] == 8192


def test_a_model_that_is_already_loaded_with_the_right_window_is_left_alone():
    running = [{"name": "atun-qwen3.8:latest", "context_length": 8192}]
    posts, events = _run_keep_loaded([running, running, running])
    assert posts == [] and events == []


def test_a_model_loaded_with_another_window_is_reloaded_with_the_servers():
    posts, events = _run_keep_loaded([[{"name": "atun-qwen3.8:latest", "context_length": 4096}]], rounds=1)
    assert len(posts) == 1 and posts[0][1]["options"]["num_ctx"] == 8192


def test_the_model_is_loaded_again_after_ollama_restarts():
    running = [{"name": "atun-qwen3.8:latest", "context_length": 8192}]
    posts, events = _run_keep_loaded([running, [], running, running], rounds=4)    # loaded; Ollama restarts (nothing running); the reload shows it running again
    assert len(posts) == 1 and [e["event"] for e in events] == ["model_loaded"]    # exactly one reload, at the round where it was missing


def test_ollama_not_up_yet_is_waited_for_and_logged_once_not_every_round():
    posts, events = _run_keep_loaded([[]], rounds=5, get_error=ConnectionError("down"))
    assert posts == [] and [e["event"] for e in events] == ["model_load_waiting"]


def test_a_failed_load_is_logged_with_its_status():
    posts, events = _run_keep_loaded([[]], rounds=1, post_status=500)
    assert events[0]["event"] == "model_load_failed" and events[0]["status"] == 500


def test_the_proxy_always_asks_for_the_servers_window_so_ollama_never_reloads(model_server):
    s, fake = model_server
    h = {"Authorization": f"Bearer {tokens.create('w', ['model'])}"}
    for asked in (2048, 8192, 999999, None):
        opts = {} if asked is None else {"num_ctx": asked}
        httpx.post(s.url + "/ollama/api/chat", headers=h, json=chat_body(options=opts))
        assert fake.seen[-1][1]["options"]["num_ctx"] == 8192, asked              # a smaller request would have loaded the model a second time


def test_the_tags_answer_tells_a_client_the_servers_window_and_reply_limit(model_server):
    s, fake = model_server
    h = {"Authorization": f"Bearer {tokens.create('t', ['model'])}"}
    data = httpx.get(s.url + "/ollama/api/tags", headers=h).json()
    assert data["atun"] == {"num_ctx": 8192, "num_predict": 8192} and [m["name"] for m in data["models"]] == ["atun-qwen3.8:latest"]


def test_after_loading_the_model_is_warmed_up_with_a_real_prompt_so_no_user_pays_for_it():
    import threading
    stop = threading.Event()
    posts, events = [], []
    calls = {"n": 0}

    def get(url, timeout=0):
        calls["n"] += 1
        stop.set()
        return _Resp({"models": []})

    def post(url, json=None, timeout=0):
        posts.append(json)
        return _Resp(status=200)
    remote.keep_loaded("http://ollama:11434", "atun-qwen3.8", 8192, "24h", interval=0.0, stop=stop, get=get, post=post, log=lambda **kw: events.append(kw), warm_prompt="Warm up. " * 5)
    assert len(posts) == 2 and posts[0]["prompt"] == "" and posts[1]["prompt"].startswith("Warm up.") and posts[1]["options"] == {"num_ctx": 8192, "num_predict": 1}
    assert [e["event"] for e in events] == ["model_loaded", "model_warmed"]



# ------------------------------------------------------------------ watching, steering and stopping a remote run
class FakeAgent:
    """What the server needs of an agent: steer, cancel, an activity report, todos. It 'works' until released or cancelled."""

    def __init__(self):
        from types import SimpleNamespace
        self.steered, self.cancelled, self._late_steer = [], False, []
        self.release = threading.Event()
        self.session_id = "feedbeef"
        self.sess = SimpleNamespace(todos=[])
        self.activity = SimpleNamespace(report=lambda todos: "step 3: running tests")

    def steer(self, text):
        self.steered.append(text)
        return True

    def cancel(self):
        self.cancelled = True
        self.release.set()
        return True


def start_runs(ws):
    agents = []

    def ask(task, path, edit, session="", owner="", on_agent=None):
        a = FakeAgent()
        agents.append(a)
        on_agent(a)
        a.release.wait(10)
        return {"answer": "stopped" if a.cancelled else "finished", "session": a.session_id}
    return Live(remote.build_app(ws, True, ask=ask)), agents


def test_a_remote_run_can_be_watched_steered_and_cancelled_by_its_owner_only(ws):
    owner = tokens.create("owner", ["read", "exec"])
    other = tokens.create("other", ["read", "exec"])
    live, agents = start_runs(ws)
    with live as s:
        result = {}
        th = threading.Thread(target=lambda: result.update(call(s.url, owner, "project_agent", {"task": "long job", "project": "alpha", "edit": True, "run_id": "job-1"}).data))
        th.start()
        for _ in range(100):
            if agents:
                break
            time.sleep(0.05)
        assert call(s.url, owner, "run_status", {"run_id": "job-1"}).data == "step 3: running tests"
        assert "sent" in call(s.url, owner, "steer_run", {"run_id": "job-1", "message": "use tabs"}).data and agents[0].steered == ["use tabs"]
        for tool, args in (("steer_run", {"run_id": "job-1", "message": "x"}), ("cancel_run", {"run_id": "job-1"}), ("run_status", {"run_id": "job-1"})):
            with pytest.raises(ToolError, match="no such running request"):
                call(s.url, other, tool, args)                                  # someone else's run is as good as absent
        with pytest.raises(ToolError, match="already running"):
            call(s.url, owner, "project_agent", {"task": "again", "project": "alpha", "edit": True, "run_id": "job-1"})
        with pytest.raises(ToolError, match="run_id"):
            call(s.url, owner, "project_agent", {"task": "x", "project": "alpha", "run_id": "../x"})
        assert "stopping" in call(s.url, owner, "cancel_run", {"run_id": "job-1"}).data
        th.join(10)
        assert result["answer"] == "stopped" and agents[0].cancelled
        with pytest.raises(ToolError, match="no such running request"):
            call(s.url, owner, "cancel_run", {"run_id": "job-1"})               # finished: the id is free again
