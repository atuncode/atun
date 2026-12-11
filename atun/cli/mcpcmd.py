"""`atun mcp list|add|remove|trust`: manage the MCP servers atun can use (see runtime/mcphub.py)."""
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

from atun.runtime import mcphub


def _read(f: Path) -> dict:
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return {}


def _write(f: Path, data: dict) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, indent=2) + "\n")
    os.chmod(f, 0o600)                                           # may name env vars for secrets: owner only


def run(action: str, name: str = "", command: Optional[List[str]] = None, url: str = "", env: Optional[List[str]] = None,
        root: Optional[Path] = None, out=sys.stdout) -> int:
    root = root or Path.cwd()
    if action == "add":
        if not name or not (command or url):
            print("usage: atun mcp add NAME -- COMMAND [ARGS...]    or    atun mcp add NAME --url https://...", file=out)
            return 2
        data = _read(mcphub.user_config())
        servers = data.setdefault("mcpServers", {})
        cmd = command or []
        conf: dict = {"url": url} if url else {"command": cmd[0], "args": cmd[1:]}
        if env:
            conf["env"] = {k: v for k, v in ((e.partition("=")[0], e.partition("=")[2] if "=" in e else "${" + e + "}") for e in env)}     # NAME=value, or NAME -> ${NAME}
        servers[name] = conf
        _write(mcphub.user_config(), data)
        print(f"added {name} to {mcphub.user_config()}. Put secrets in your environment and reference them as ${{VAR}}.", file=out)
        return 0
    if action == "remove":
        data = _read(mcphub.user_config())
        if name not in data.get("mcpServers", {}):
            print(f"no server named {name!r} in {mcphub.user_config()}", file=out)
            return 1
        del data["mcpServers"][name]
        _write(mcphub.user_config(), data)
        print(f"removed {name}", file=out)
        return 0
    if action == "trust":
        f = root / ".atun" / "mcp.json"
        if not f.is_file():
            print(f"no {f}", file=out)
            return 1
        print(f.read_text(), file=out)
        print("The servers above will be started as programs on this machine.", file=out)
        if sys.stdin.isatty() and input("Trust this file? [y/N] ").strip().lower() not in ("y", "yes"):
            print("not trusted", file=out)
            return 1
        print(f"trusted ({mcphub.trust_project(f)}); a later change to the file needs trusting again", file=out)
        return 0
    # list
    specs, notes = mcphub.load_specs(root)
    for n in notes:
        print(f"! {n}", file=out)
    if not specs:
        print(f"no MCP servers configured. Add one: atun mcp add NAME -- COMMAND ARGS   (config: {mcphub.user_config()})", file=out)
        return 0
    hub = mcphub.Hub(specs)
    try:
        hub.connect()
        for s in specs:
            print(f"{s.name} [{s.source}]: {hub.status.get(s.name, '?')}", file=out)
            for t in (t for t in hub.tools if t.server == s.name):
                print(f"    mcp__{s.name}__{t.name}  {'read-only' if t.read_only else 'asks first'}  {t.description.splitlines()[0][:70] if t.description else ''}", file=out)
    finally:
        hub.close()
    return 0
