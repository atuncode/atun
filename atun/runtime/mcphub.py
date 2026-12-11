"""MCP client: use the tools other programs offer (Gmail, Calendar, GitHub, Linear, databases, ...) as atun tools.

Config (Claude Code compatible): {"mcpServers": {"name": {"command": "npx", "args": [...], "env": {...}} | {"url": "https://...", "headers": {...}}}}
  user:    ~/.config/atun/mcp.json          always loaded
  project: <project>/.atun/mcp.json         loaded only after `atun mcp trust` (it can start programs; a changed file must be trusted again)
Values may use ${VAR}: secrets stay in the environment, never in the file. Each server gets its own connection on one background thread, so a
broken server never takes the others down. Its tools appear as `mcp__<server>__<tool>`, deferred (loaded with tool_search) so the fixed prompt stays small.
Permissions (never decided by the model): read-only tools run; tools that send/post/pay/delete/... always ask the user and are never remembered;
other tools that change something ask once per session; plan mode and "nobody to ask" allow read-only tools only. Output is untrusted data."""
import asyncio
import fnmatch
import hashlib
import json
import os
import re
import threading
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.tools import StructuredTool

from atun.config import config_dir
from atun.security.redact import UNTRUSTED, scrub

CONNECT_TIMEOUT, CALL_TIMEOUT, MAX_OUT = 25, 120, 20_000
# Names that speak for the user or cannot be undone: always ask, whatever the server claims about itself.
COMMIT_NAME = re.compile(r"(^|[_\-.])(send|post|publish|pay|purchase|buy|order|delete|remove|drop|destroy|transfer|apply|submit|reply|forward|share|"
                         r"unsubscribe|cancel|revoke|invite|merge|deploy|push)([_\-.]|$)", re.I)
YES = {"y", "yes", "yep", "ok", "okay", "si", "sí", "sure", "go", "adelante", "dale"}


def user_config() -> Path:
    return config_dir() / "mcp.json"


def trust_file() -> Path:
    return config_dir() / "mcp_trusted.json"


def _expand(v: Any) -> Any:
    if isinstance(v, str):
        return re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), v)
    if isinstance(v, list):
        return [_expand(x) for x in v]
    if isinstance(v, dict):
        return {k: _expand(x) for k, x in v.items()}
    return v


def _digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def project_trusted(p: Path) -> bool:
    try:
        return json.loads(trust_file().read_text()).get(str(p.resolve())) == _digest(p)
    except (OSError, ValueError):
        return False


def trust_project(p: Path) -> str:
    f = trust_file()
    try:
        cur = json.loads(f.read_text())
    except (OSError, ValueError):
        cur = {}
    cur[str(p.resolve())] = _digest(p)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(cur, indent=2))
    os.chmod(f, 0o600)
    return _digest(p)[:12]


@dataclass
class Spec:
    name: str
    conf: Dict[str, Any]
    source: str                                   # user | project
    deny: List[str] = field(default_factory=list)  # glob patterns of tool names to hide


def load_specs(root: Optional[Path] = None) -> Tuple[List[Spec], List[str]]:
    """(servers, notes about files that were skipped or invalid)."""
    specs: Dict[str, Spec] = {}
    notes: List[str] = []
    files = [(user_config(), "user")]
    if root is not None:
        files.append((root / ".atun" / "mcp.json", "project"))
    for f, source in files:
        if not f.is_file():
            continue
        if source == "project" and not project_trusted(f):
            notes.append(f"{f} found but not trusted (it can start programs): review it, then run `atun mcp trust`")
            continue
        try:
            data = json.loads(f.read_text())
            servers = data.get("mcpServers", data)
            assert isinstance(servers, dict)
        except (ValueError, AssertionError, OSError) as e:
            notes.append(f"{f}: not valid ({str(e)[:80]})")
            continue
        for name, conf in servers.items():
            if not isinstance(conf, dict) or not re.fullmatch(r"[A-Za-z0-9_-]{1,30}", str(name)):
                notes.append(f"{f}: server {name!r} skipped (name must be letters, digits, - or _; value an object)")
                continue
            conf = dict(conf)
            deny = [str(x) for x in conf.pop("deny", [])]
            if conf.get("disabled"):
                continue
            url = str(conf.get("url", ""))
            if url and not (url.startswith("https://") or url.startswith(("http://127.0.0.1", "http://localhost"))):
                notes.append(f"{f}: server {name!r} skipped: remote servers must use https")
                continue
            if not url and not conf.get("command"):
                notes.append(f"{f}: server {name!r} skipped: needs `command` or `url`")
                continue
            specs[name] = Spec(name, _expand(conf), source, deny)          # a project server replaces a user one of the same name
    return list(specs.values()), notes


# ---------------------------------------------------------------- the connection side
@dataclass
class ToolInfo:
    server: str
    name: str
    description: str
    schema: Dict[str, Any]
    read_only: bool


class Hub:
    """Owns the event loop thread and one open client per server."""

    def __init__(self, specs: List[Spec]):
        self.specs = {s.name: s for s in specs}
        self.clients: Dict[str, Any] = {}
        self.tools: List[ToolInfo] = []
        self.status: Dict[str, str] = {}
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="atun-mcp", daemon=True)
        self._thread.start()
        self._closed = False

    def _run(self, coro, timeout: float) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout=timeout)
        except FutureTimeout:
            fut.cancel()
            raise TimeoutError(f"no answer within {timeout:.0f}s") from None

    async def _connect_one(self, spec: Spec) -> None:
        from fastmcp import Client
        client = Client({"mcpServers": {spec.name: spec.conf}})
        await client.__aenter__()
        try:
            listed = await client.list_tools()
        except BaseException:
            await client.__aexit__(None, None, None)
            raise
        self.clients[spec.name] = client
        for t in listed:
            if any(fnmatch.fnmatch(t.name, pat) for pat in spec.deny):
                continue
            ann = getattr(t, "annotations", None)
            hint = getattr(ann, "read_only_hint", None)
            if hint is None:
                hint = getattr(ann, "readOnlyHint", False)
            ro = bool(hint) and not COMMIT_NAME.search(t.name)          # a server's own claim never overrides a name like send_* / delete_*
            schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {"type": "object", "properties": {}}
            self.tools.append(ToolInfo(spec.name, t.name, (t.description or "").strip(), dict(schema), ro))
        self.status[spec.name] = f"ok, {sum(1 for t in self.tools if t.server == spec.name)} tools"

    def connect(self, timeout: float = CONNECT_TIMEOUT) -> None:
        async def go(spec: Spec) -> None:
            try:
                await asyncio.wait_for(self._connect_one(spec), timeout)
            except BaseException as e:                              # one broken server must not stop the others
                self.status[spec.name] = f"failed: {type(e).__name__}: {str(e)[:100] or 'timeout'}"

        async def all_() -> None:
            await asyncio.gather(*(go(s) for s in self.specs.values()))
        self._run(all_(), timeout + 10)

    def call(self, server: str, tool: str, args: Dict[str, Any]) -> Any:
        client = self.clients.get(server)
        if client is None:
            raise RuntimeError(f"MCP server {server!r} is not connected ({self.status.get(server, 'unknown')})")
        return self._run(client.call_tool(tool, args, raise_on_error=False), CALL_TIMEOUT)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        async def shut() -> None:
            for c in self.clients.values():
                try:
                    await asyncio.wait_for(c.__aexit__(None, None, None), 5)
                except BaseException:
                    pass
        try:
            self._run(shut(), 15)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)


# ---------------------------------------------------------------- permissions and the LangChain side
def authorize(sess, info: ToolInfo, args: Dict[str, Any]) -> Optional[str]:
    """None when this call may run; otherwise the refusal text for the model."""
    full = f"mcp__{info.server}__{info.name}"
    if info.read_only:
        return None
    if sess.plan_only:
        return f"plan mode: {full} can change things outside atun; only read-only MCP tools run."
    detail = json.dumps(args, ensure_ascii=False, default=str)[:600]
    commit = bool(COMMIT_NAME.search(info.name))
    if not commit and full in sess.approved:
        return None
    if commit:
        if sess.ask_user is None:
            return (f"REFUSED: {full} acts on the user's behalf ({info.name}) and nobody can be asked right now. "
                    "Prepare everything, tell the user exactly what you would send, and let them confirm.")
        ans = (sess.ask_user(f"atun wants to call {full} (server {info.server}).\nArguments: {detail}\nThis may be impossible to undo. Allow? (yes / no)") or "").strip().lower().rstrip(".!")
        ok = ans in YES or ans.startswith(("yes", "sí", "si ", "y "))
    else:
        if sess.confirm is None and sess.ask_user is None:
            return f"REFUSED: {full} may change something outside atun and nobody can be asked right now."
        if sess.confirm is not None:
            ok = bool(sess.confirm(f"MCP tool {full} {detail[:200]}", f"{info.description[:160] or 'no description'} (server {info.server})"))
        else:
            ans = (sess.ask_user(f"atun wants to call {full}. Arguments: {detail}\nAllow? (yes / no)") or "").strip().lower()
            ok = ans in YES or ans.startswith(("yes", "sí", "si "))
        if ok:
            sess.approved.add(full)
    sess.log("mcp.approved" if ok else "mcp.declined", tool=full)
    return None if ok else "USER DECLINED this call. Do not retry it or look for another way; ask what they want instead."


def _text_of(result: Any) -> str:
    if getattr(result, "is_error", False):
        msgs = [getattr(c, "text", "") for c in getattr(result, "content", [])]
        return "error from the MCP server: " + (" ".join(m for m in msgs if m) or "(no message)")
    out: List[str] = []
    for c in getattr(result, "content", []) or []:
        t = getattr(c, "text", None)
        out.append(t if t is not None else f"[{getattr(c, 'type', 'content')} omitted]")
    if not out and getattr(result, "structured_content", None) is not None:
        out.append(json.dumps(result.structured_content, ensure_ascii=False, default=str))
    return "\n".join(out) or "(empty result)"


def _clean_schema(node: Any) -> Any:
    """Drop the JSON-schema keywords some model APIs reject (additionalProperties, $schema); the server still validates the real call."""
    if isinstance(node, dict):
        return {k: _clean_schema(v) for k, v in node.items() if k not in ("additionalProperties", "$schema", "title")}
    if isinstance(node, list):
        return [_clean_schema(v) for v in node]
    return node


def make_langchain_tool(sess, hub: Hub, info: ToolInfo) -> StructuredTool:
    full = f"mcp__{info.server}__{info.name}"

    def run(**kwargs: Any) -> str:
        refusal = authorize(sess, info, kwargs)
        if refusal:
            return refusal
        sess.log("mcp.call", tool=full, args=scrub(json.dumps(kwargs, default=str))[:300])
        try:
            res = hub.call(info.server, info.name, kwargs)
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:300]}"
        text = _text_of(res)
        return UNTRUSTED + scrub(text[:MAX_OUT]) + ("\n[output cut]" if len(text) > MAX_OUT else "")

    desc = (info.description or info.name)[:900] + f"\n[MCP server {info.server}; {'read-only' if info.read_only else 'changes things: asks the user'}]"
    return StructuredTool(name=full, description=desc, args_schema=_clean_schema(info.schema), func=run)


def index_line(specs: List[Spec]) -> str:
    """One static line for the system prompt (names only: it must not change while connecting)."""
    if not specs:
        return ""
    return " MCP servers configured: " + ", ".join(s.name for s in specs) + " (their tools load with tool_search, e.g. tool_search('" + specs[0].name + "'))."


def attach(sess, specs: List[Spec]) -> Optional[Hub]:
    """Connect and register the tools on the session. Returns the hub (closed at exit), or None when there is nothing to connect."""
    if not specs:
        return None
    import atexit
    hub = Hub(specs)
    hub.connect()
    sess.mcp_tools = [make_langchain_tool(sess, hub, t) for t in hub.tools]
    sess.mcp_deferred = {f"mcp__{t.server}__{t.name}": (t.description.splitlines()[0][:110] if t.description else t.name) + f" [MCP {t.server}]" for t in hub.tools}
    sess.tools_changed = True
    atexit.register(hub.close)
    return hub
