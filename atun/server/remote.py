"""atun as a network service (MCP over HTTP) for a server such as an EC2 box running the Qwen coder. Run: `atun serve --http`.

The server's model is offered to other atun clients at /ollama/ (scope `model`, see model_proxy). Closed by default: with no token every request is rejected (401) until the first one is created. Layers: (1) a reverse proxy in front does TLS (see server/Caddyfile);
(2) with ATUN_REQUIRE_HTTPS (on by default) it refuses any request the proxy did not mark https (X-Forwarded-Proto), so tokens never travel in clear text even if the proxy is misconfigured; this app requires `Authorization: Bearer <token>` on every MCP request (tokens.py), locks an IP out after repeated failures, caps request
size and answers `/healthz` with a bare "ok"; (3) tools are scoped: `read` asks the agent about a project in plan mode, `exec` (plus
ATUN_REMOTE_EXEC=1) may edit files and run code; (4) every project path is confined to ATUN_REMOTE_ROOT; (5) each call is audit-logged
(token NAME, never the token). Nothing here trusts the client to say who it is or where to work."""
import inspect
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from atun.server import tokens

MAX_BODY = 1_000_000
MAX_MODEL_BODY = 32_000_000                      # a long chat history (repo map, file contents) is far bigger than an MCP call
MODEL_ROUTES = {("POST", "api/chat"), ("POST", "api/generate"), ("POST", "api/embed"), ("POST", "api/show"), ("GET", "api/tags"), ("GET", "api/version")}
SESSION_ID = re.compile(r"[0-9a-f]{8}")
RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
REMOTE_TURN_TIMEOUT = int(os.environ.get("ATUN_REMOTE_TURN_TIMEOUT", "1800"))      # a remote turn nobody can see must end by itself (a client that vanished cannot cancel it)


class Run:
    """One running project_agent call, addressable by the caller that started it (run_id) so it can be watched, steered and stopped."""

    def __init__(self, edit: bool):
        self.edit = edit
        self.agent: Any = None
        self.cancelled = False                                      # cancel_run arrived before the agent existed
        self.pending: List[str] = []                                # steer_run messages that arrived before it existed

    def attach(self, agent: Any) -> None:
        self.agent = agent
        agent._late_steer.extend(self.pending)                      # delivered with its first request
        self.pending = []
FAIL_LIMIT, FAIL_WINDOW, LOCK_BASE, LOCK_MAX = 5, 600, 900, 86_400


def audit(**kw: Any) -> None:
    print(json.dumps({"t": int(time.time()), **kw}, ensure_ascii=False, default=str), file=sys.stderr, flush=True)


class HashedTokenVerifier(TokenVerifier):
    async def verify_token(self, token: str) -> Optional[AccessToken]:
        hit = tokens.verify(token)
        if hit is None:
            return None
        name, scopes, expires = hit
        return AccessToken(token="***", client_id=name, scopes=scopes, expires_at=expires)       # the raw token is never kept


def _caller() -> AccessToken:
    t = get_access_token()
    if t is None:
        raise ToolError("not authenticated")
    return t


def need(scope: str) -> AccessToken:
    t = _caller()
    if scope not in (t.scopes or []):
        audit(event="denied", caller=t.client_id, scope=scope)
        raise ToolError(f"this token has no {scope!r} scope")
    return t


def jail(root: Path, project: str) -> Path:
    """`project` is a folder name or relative path UNDER root. Absolute paths, .. and symlinks that leave root are refused."""
    if not project or project.startswith(("/", "~")) or "\x00" in project:
        raise ToolError("project must be a folder inside the workspace (relative path)")
    p = (root / project).resolve()
    if not p.is_relative_to(root.resolve()) or not p.is_dir():
        raise ToolError(f"no such project under the workspace: {project!r}")
    return p


def build_server(root: Path, allow_exec: bool, ask: Optional[Callable[..., Dict[str, Any]]] = None, run_code: Optional[Callable[..., dict]] = None,
                 run_task: Optional[Callable[..., dict]] = None) -> FastMCP:
    """The tool surface. `ask`/`run_code`/`run_task` are injectable so tests need no model."""
    from atun.core import sessions
    from atun.core.agent import ProjectAgent
    from atun.core.script import run_code as _run_code
    from atun.core.script import run_task as _run_task
    from atun.runtime.session import Session

    def default_ask(task: str, path: Path, edit: bool, session: str = "", owner: str = "", on_agent: Optional[Callable[[Any], None]] = None) -> Dict[str, Any]:
        """One turn, optionally continuing a saved session. Returns {"answer", "session"}; the session is saved so the next call can resume it.
        `on_agent` is told about the agent as soon as it exists, so the caller's run can be steered or cancelled while it works."""
        sess = Session(root=path, plan_only=not edit, allow_mutating=False, mode="auto" if edit else "manual")      # auto: edit=true is already limited to exec-scoped tokens on a server started with ATUN_REMOTE_EXEC=1; in auto-edit every test run was refused (nobody to ask)
        agent = ProjectAgent(sess)
        if session:
            agent.resume(sessions.load_session(session))
            sess.plan_only = not edit                                    # what this call may do is decided now, not by the saved session
            agent._build()
        agent.owner = owner                                              # type: ignore[attr-defined]  # saved with the session: only this caller may resume it
        agent.deadline = time.time() + REMOTE_TURN_TIMEOUT
        if on_agent is not None:
            on_agent(agent)
            if getattr(agent, "_remote_cancelled", False):               # cancelled before it ever started
                return {"answer": "(cancelled before it started)", "session": agent.session_id}
        answer = agent.ask(task, typed=task)
        sessions.save_session(agent)
        return {"answer": answer, "session": agent.session_id}

    ask = ask or default_ask
    takes_agent = "on_agent" in inspect.signature(ask).parameters
    busy: Dict[str, threading.Lock] = {}
    runs: Dict[tuple, Run] = {}                                           # (caller, run_id) -> the call in progress
    run_code = run_code or _run_code
    run_task = run_task or _run_task
    mcp = FastMCP("atun", auth=HashedTokenVerifier(),
                  instructions="Coding agent running on a private server. Tools need a bearer token with the right scope.")
    root = root.resolve()

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_projects() -> List[str]:
        """Folders available in the server workspace."""
        t = need("read")
        audit(event="call", caller=t.client_id, tool="list_projects")
        return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith("."))

    def own_session(session: str, caller: str, path: Path) -> None:
        """Refuse (with the same message whether it exists or not) a session id that is malformed, someone else's, or for another project."""
        if not SESSION_ID.fullmatch(session):
            raise ToolError("unknown session")
        try:
            data = sessions.load_session(session)
        except (OSError, ValueError):
            raise ToolError("unknown session") from None
        if data.get("owner") != caller or data.get("root") != str(path):
            raise ToolError("unknown session")

    @mcp.tool()
    def project_agent(task: str, project: str, edit: bool = False, session: str = "", run_id: str = "") -> Dict[str, Any]:
        """Ask the coding agent about a project folder in the workspace. Read-only by default; edit=true (needs the exec scope and a server that allows it) lets it change files. Returns {answer, session}: pass `session` back to continue that conversation (also to resume work that was cut short: task="continue"). Pass a `run_id` of your choice (letters, digits, - _) to be able to watch it with run_status, change its course with steer_run or stop it with cancel_run from another call while it works; a run also ends by itself after ATUN_REMOTE_TURN_TIMEOUT seconds."""
        t = need("exec" if edit else "read")
        if edit and not allow_exec:
            raise ToolError("editing is disabled on this server (ATUN_REMOTE_EXEC is not 1)")
        path = jail(root, project)
        if session:
            own_session(session, t.client_id, path)
        if run_id and not RUN_ID.fullmatch(run_id):
            raise ToolError("run_id: 1-40 letters, digits, - or _")
        lock_key = session or f"new-{t.client_id}-{time.time()}"
        lock = busy.setdefault(lock_key, threading.Lock())
        if not lock.acquire(blocking=False):
            raise ToolError("that session is busy with another request")
        run = Run(edit)
        if run_id:
            if runs.setdefault((t.client_id, run_id), run) is not run:
                lock.release()
                raise ToolError("that run_id is already running")
        started = time.time()
        audit(event="call", caller=t.client_id, tool="project_agent", project=project, edit=edit, chars=len(task), session=session or "new", run_id=run_id or None)

        def attach(agent: Any) -> None:
            run.attach(agent)
            agent._remote_cancelled = run.cancelled
        try:
            out = ask(task, path, edit, session, t.client_id, **({"on_agent": attach} if takes_agent else {}))
        finally:
            lock.release()
            if run_id:
                runs.pop((t.client_id, run_id), None)
            if not session:
                busy.pop(lock_key, None)                                     # a one-off key would otherwise stay in the dict forever
        audit(event="done", caller=t.client_id, tool="project_agent", seconds=round(time.time() - started, 1), session=out.get("session"))
        return out

    def find_run(run_id: str) -> tuple:
        t = _caller()
        run = runs.get((t.client_id, run_id)) if RUN_ID.fullmatch(run_id or "") else None
        if run is None:
            raise ToolError("no such running request (it may have finished)")           # same answer for someone else's run: no probing
        need("exec" if run.edit else "read")
        return t, run

    @mcp.tool()
    def steer_run(run_id: str, message: str) -> str:
        """Tell a run you started (project_agent with a run_id) something new while it works: it sees the message before its next step."""
        t, run = find_run(run_id)
        audit(event="call", caller=t.client_id, tool="steer_run", run_id=run_id, chars=len(message))
        text = message.strip()[:4000]
        if not text:
            raise ToolError("message is empty")
        if run.agent is None:
            run.pending.append(text)
            return "queued: it sees this when it starts"
        return "sent: it sees this before its next step" if run.agent.steer(text) else "it has just finished: send this as a new request"

    @mcp.tool()
    def cancel_run(run_id: str) -> str:
        """Stop a run you started (project_agent with a run_id). What it did so far is kept and the session can be resumed with task="continue"."""
        t, run = find_run(run_id)
        audit(event="call", caller=t.client_id, tool="cancel_run", run_id=run_id)
        if run.agent is None:
            run.cancelled = True
            return "cancelled: it had not started yet"
        return "stopping: what was done is kept" if run.agent.cancel() else "it has just finished"

    @mcp.tool(annotations={"readOnlyHint": True})
    def run_status(run_id: str) -> str:
        """What a run you started is doing right now (its current step, tool, and open task list)."""
        t, run = find_run(run_id)
        if run.agent is None:
            return "starting"
        return run.agent.activity.report(run.agent.sess.todos)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_sessions(project: str = "") -> List[Dict[str, Any]]:
        """Your saved conversations (id, project, title, turns, last update), newest first, to resume with project_agent(session=...)."""
        t = need("read")
        audit(event="call", caller=t.client_id, tool="list_sessions")
        out = []
        for m in sessions.list_sessions(root=jail(root, project) if project else None):
            try:
                if sessions.load_session(m.id).get("owner") == t.client_id and Path(m.root).is_relative_to(root):
                    out.append({"id": m.id, "project": Path(m.root).name, "title": m.title, "turns": m.turns, "updated": int(m.updated)})
            except (OSError, ValueError):
                continue
        return out

    if allow_exec:
        @mcp.tool()
        def run_code_tool(code: str, language: str = "python", stdin: str = "") -> dict:
            """Run code (python or perl) in the server's sandbox. Needs the exec scope."""
            t = need("exec")
            audit(event="call", caller=t.client_id, tool="run_code", language=language, chars=len(code))
            return run_code(code, language, stdin)

        @mcp.tool()
        def generate_and_run(task: str, language: str = "python", max_attempts: int = 4, stdin: str = "") -> dict:
            """Plan, write, run and self-debug a program with the server's model. Needs the exec scope."""
            t = need("exec")
            audit(event="call", caller=t.client_id, tool="generate_and_run", language=language, chars=len(task))
            return run_task(task, language, min(max_attempts, 6), stdin)
    return mcp


def _bearer(request: Request) -> Optional[tuple]:
    h = request.headers.get("authorization", "")
    scheme, _, tok = h.partition(" ")
    return tokens.verify(tok.strip()) if scheme.lower() == "bearer" and tok.strip() else None


def model_proxy(upstream: str, models: List[str], max_ctx: int, keep_alive: str, max_predict: int = 0) -> Route:
    """/ollama/<api path>: the server's model for another atun, behind the same tokens (scope `model`). Least privilege: only chat, generate, embed, show,
    tags and version; only the models listed; the context window and reply length are capped and keep_alive is the server's, so a client can neither
    pull/delete/create models nor exhaust the GPU or evict the model. Prompts are never logged.
    The longest reply is `max_predict` (ATUN_MAX_PREDICT), by default the whole context window: nothing longer fits anyway, so a long document is not cut
    off, while "no limit" from a client (num_predict -1, -2 or 0) can never mean an endless generation."""
    cap = max_predict if max_predict > 0 else max_ctx
    allowed = set(models) | {m + ":latest" for m in models if ":" not in m}

    async def handler(request: Request) -> Response:
        who = _bearer(request)
        if who is None:
            return Response("unauthorized", 401, headers={"www-authenticate": "Bearer"})
        name, scopes, _ = who
        if "model" not in scopes:
            audit(event="denied", caller=name, scope="model")
            return Response("this token has no 'model' scope", 403)
        path = request.path_params["path"].strip("/")
        if (request.method, path) not in MODEL_ROUTES:
            return JSONResponse({"error": "not available on this server"}, 404)
        body: Optional[bytes] = None
        meta: Dict[str, Any] = {}
        if request.method == "POST":
            try:
                obj = json.loads(await request.body() or b"{}")
                assert isinstance(obj, dict)
            except (ValueError, AssertionError):
                return JSONResponse({"error": "bad JSON"}, 400)
            m = obj.get("model") or obj.get("name")
            if m not in allowed:
                return JSONResponse({"error": f"model {str(m)[:60]!r} is not available on this server"}, 404)
            if path in ("api/chat", "api/generate"):
                raw_opts = obj.get("options")
                opts: Dict[str, Any] = raw_opts if isinstance(raw_opts, dict) else {}
                opts["num_ctx"] = max_ctx                                             # the SERVER owns the window: every request asks for the one the model is loaded with, so Ollama never reloads it
                asked = int(opts.get("num_predict") or 0)
                opts["num_predict"] = cap if asked <= 0 else min(asked, cap)          # absent, 0, -1 (no limit) or -2 (fill the context): the server's maximum
                obj["options"] = opts
                obj["keep_alive"] = keep_alive
            meta = {"model": m, "stream": obj.get("stream", True)}
            body = json.dumps(obj).encode()
        audit(event="call", caller=name, tool=f"model:{path}", bytes=len(body or b""), **meta)
        client = httpx.AsyncClient(timeout=httpx.Timeout(1800, connect=10))
        try:
            req = client.build_request(request.method, f"{upstream.rstrip('/')}/{path}", content=body, headers={"content-type": "application/json"})
            resp = await client.send(req, stream=True)
        except httpx.HTTPError as e:
            await client.aclose()
            return JSONResponse({"error": f"the model server did not answer ({type(e).__name__})"}, 502)
        if path == "api/tags" and resp.status_code == 200:                       # only the models this server offers
            data = json.loads(await resp.aread())
            await resp.aclose()
            await client.aclose()
            data["models"] = [x for x in data.get("models", []) if x.get("name") in allowed or x.get("model") in allowed]
            data["atun"] = {"num_ctx": max_ctx, "num_predict": cap}                  # a client can learn the window (and size its history for it) at login
            return JSONResponse(data)

        async def pump():
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                await resp.aclose()
                await client.aclose()
        return StreamingResponse(pump(), status_code=resp.status_code, media_type=resp.headers.get("content-type", "application/json"),
                                 background=BackgroundTask(client.aclose))
    return Route("/ollama/{path:path}", handler, methods=["GET", "POST"])


class Guard:
    """ASGI front door: health check, request-size cap, security headers, and a per-IP lockout after repeated 401/403s."""

    def __init__(self, app: Any, limit: int = FAIL_LIMIT, window: int = FAIL_WINDOW, lock_base: int = LOCK_BASE, require_https: bool = False):
        self.app, self.limit, self.window, self.lock_base, self.require_https = app, limit, window, lock_base, require_https
        self.fails: Dict[str, List[float]] = {}
        self.locked: Dict[str, float] = {}
        self.strikes: Dict[str, int] = {}

    @staticmethod
    def _last(scope: dict, name: bytes) -> str:
        """The LAST value of a forwarded header: the one the trusted proxy itself added. Anything a client wrote sits to its left and is ignored,
        so this holds whether nginx replaces the header or appends to it ($proxy_add_x_forwarded_for)."""
        vals = [v.decode("latin-1") for k, v in scope.get("headers", []) if k == name]
        return vals[-1].split(",")[-1].strip() if vals else ""

    def _ip(self, scope: dict) -> str:
        c = scope.get("client")
        return self._last(scope, b"x-forwarded-for") or (c[0] if c else "unknown")

    def _https(self, scope: dict) -> bool:
        return scope.get("scheme") in ("https", "wss") or self._last(scope, b"x-forwarded-proto").lower() == "https"

    async def _reply(self, send: Any, status: int, body: bytes, extra: Optional[List[tuple]] = None) -> None:
        headers = [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode()), (b"cache-control", b"no-store"),
                   (b"x-content-type-options", b"nosniff"), *(extra or [])]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        ip, path, now = self._ip(scope), scope.get("path", ""), time.time()
        if path == "/healthz":
            return await self._reply(send, 200, b"ok")
        if self.require_https and not self._https(scope):
            audit(event="plain_http_refused", ip=ip, path=path)
            return await self._reply(send, 403, b"https required: send requests through the TLS proxy")
        if self.locked.get(ip, 0) > now:
            audit(event="locked_out", ip=ip, path=path)
            return await self._reply(send, 429, b"too many failed attempts", [(b"retry-after", str(int(self.locked[ip] - now)).encode())])
        for k, v in scope.get("headers", []):
            if k == b"content-length" and v.isdigit() and int(v) > (MAX_MODEL_BODY if path.startswith("/ollama/") else MAX_BODY):
                return await self._reply(send, 413, b"request too large")
        status = {"code": 0}

        async def watch(msg: dict) -> None:
            if msg["type"] == "http.response.start":
                status["code"] = msg["status"]
                msg.setdefault("headers", []).extend([(b"x-content-type-options", b"nosniff"), (b"cache-control", b"no-store")])
            await send(msg)
        await self.app(scope, receive, watch)
        guessed = any(k == b"authorization" for k, _ in scope.get("headers", []))          # a token WAS presented (and refused): that is a guess. No token at all is not
        if status["code"] == 401 and guessed:
            recent = [t for t in self.fails.get(ip, []) if now - t < self.window] + [now]
            self.fails[ip] = recent
            audit(event="auth_failed", ip=ip, path=path, status=status["code"], recent=len(recent))
            if len(recent) >= self.limit:
                n = self.strikes[ip] = self.strikes.get(ip, 0) + 1
                self.locked[ip] = now + min(self.lock_base * 2 ** (n - 1), LOCK_MAX)
                self.fails[ip] = []
                audit(event="lockout", ip=ip, seconds=int(self.locked[ip] - now))
        elif 200 <= status["code"] < 300:
            self.fails.pop(ip, None)


def build_app(root: Path, allow_exec: bool, allowed_hosts: Optional[List[str]] = None, require_https: bool = False, ollama_url: str = "http://ollama:11434",
              models: Optional[List[str]] = None, max_ctx: int = 32768, keep_alive: str = "24h", max_predict: int = 0, **injected: Any) -> Any:
    """The ASGI app (Guard around the MCP HTTP app). With no token yet it starts and rejects EVERY request (nobody can authenticate): never open.
    Tokens are read on each request, so the first one created later works at once, without a restart."""
    mcp = build_server(root, allow_exec, **injected)
    app = mcp.http_app(path="/mcp", stateless_http=True, allowed_hosts=allowed_hosts)
    app.router.routes.insert(0, model_proxy(ollama_url, models or [], max_ctx, keep_alive, max_predict))
    return Guard(app, require_https=require_https)


def keep_loaded(upstream: str, model: str, max_ctx: int, keep_alive: str, interval: float = 60.0, stop: Optional[threading.Event] = None,
                get: Any = None, post: Any = None, log: Any = None, warm_prompt: str = "") -> None:
    """Load the model at startup and keep it loaded: every `interval` seconds ask Ollama what is running; when the model is missing (first start, Ollama was
    restarted, it was unloaded) or is loaded with another window, load it with the server's window. A user's first request then never waits for 22 GB
    to come off the disk, and every request finds the model as loaded. Failures are logged once per change, not every minute."""
    get, post, log = get or httpx.get, post or httpx.post, log or audit
    stop = stop or threading.Event()
    want = {model, model + ":latest"} if ":" not in model else {model}
    last_error = ""
    while not stop.is_set():
        try:
            running = get(f"{upstream.rstrip('/')}/api/ps", timeout=10).json().get("models", [])
            mine = [m for m in running if (m.get("name") in want or m.get("model") in want)]
            if not mine or any(int(m.get("context_length") or max_ctx) != max_ctx for m in mine):
                t0 = time.time()
                r = post(f"{upstream.rstrip('/')}/api/generate", json={"model": model, "prompt": "", "stream": False, "keep_alive": keep_alive, "options": {"num_ctx": max_ctx}},
                         timeout=httpx.Timeout(900, connect=10))
                ok = 200 <= r.status_code < 300
                log(event="model_loaded" if ok else "model_load_failed", model=model, num_ctx=max_ctx, seconds=round(time.time() - t0, 1), status=r.status_code)
                last_error = "" if ok else f"http {r.status_code}"
                if ok and warm_prompt:                             # the first real batch of a new GPU can take ~30 s (kernels are built on first use): pay it now, not on a user
                    t1 = time.time()
                    w = post(f"{upstream.rstrip('/')}/api/generate", json={"model": model, "prompt": warm_prompt, "stream": False, "keep_alive": keep_alive,
                                                                             "options": {"num_ctx": max_ctx, "num_predict": 1}}, timeout=httpx.Timeout(900, connect=10))
                    log(event="model_warmed", model=model, seconds=round(time.time() - t1, 1), status=w.status_code)
            else:
                last_error = ""
        except Exception as e:                                     # Ollama not up yet, a network blip: try again next round
            if f"{type(e).__name__}" != last_error:
                log(event="model_load_waiting", model=model, error=type(e).__name__)
            last_error = type(e).__name__
        stop.wait(interval)

def main(host: str = "0.0.0.0", port: int = 8765) -> int:
    import uvicorn
    root = Path(os.environ.get("ATUN_REMOTE_ROOT") or Path.home() / "atun-workspace").resolve()
    if not tokens.listing():                                     # closed, not broken: every request is rejected until the first token exists
        audit(event="no_tokens", hint="create one: docker compose exec atun atun token create NAME --scope read", file=str(tokens.tokens_file()))
    root.mkdir(parents=True, exist_ok=True)
    hosts = [h.strip() for h in os.environ.get("ATUN_ALLOWED_HOSTS", "").split(",") if h.strip()] or None
    try:
        models = [m.strip() for m in (os.environ.get("ATUN_MODEL", "") + "," + os.environ.get("ATUN_REMOTE_MODELS", "")).split(",") if m.strip()]
        app = build_app(root, os.environ.get("ATUN_REMOTE_EXEC") == "1", hosts, require_https=os.environ.get("ATUN_REQUIRE_HTTPS", "1") != "0",
                        ollama_url=os.environ.get("OLLAMA_BASE_URL", "http://ollama:11434"), models=models,
                        max_ctx=int(os.environ.get("ATUN_NUM_CTX", "32768")), keep_alive=os.environ.get("OLLAMA_KEEP_ALIVE", "24h"),
                        max_predict=int(os.environ.get("ATUN_MAX_PREDICT", "0")))
    except RuntimeError as e:
        print(f"cannot start: {e}", file=sys.stderr)
        return 2
    if os.environ.get("ATUN_PRELOAD", "1") != "0" and models:
        threading.Thread(target=keep_loaded, daemon=True, name="keep-model-loaded",
                         args=(os.environ.get("OLLAMA_BASE_URL", "http://ollama:11434"), models[0], int(os.environ.get("ATUN_NUM_CTX", "32768")),
                               os.environ.get("OLLAMA_KEEP_ALIVE", "24h")), kwargs={"warm_prompt": "Warm up. " * 250}).start()
    audit(event="start", root=str(root), exec=os.environ.get("ATUN_REMOTE_EXEC") == "1", https_required=os.environ.get("ATUN_REQUIRE_HTTPS", "1") != "0", tokens=len(tokens.listing()), hosts=hosts)
    uvicorn.run(app, host=host, port=port, proxy_headers=False,            # Guard reads the proxy's own X-Forwarded-* entries itself
                server_header=False, log_level="warning", timeout_keep_alive=15)
    return 0
