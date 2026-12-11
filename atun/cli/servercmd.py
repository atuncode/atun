"""`atun server ...` and `atun serve --docker`: run and manage the dockerized server (Ollama + the authenticated API).

Two folders, never mixed: the TEMPLATES (docker-compose.yml, Dockerfile, nginx example: the `server/` folder of the source checkout, nothing deployment-specific
in it) and YOUR CONFIGURATION in ~/.atun/server/ (the `.env` with the host name, model and secrets, and `mcp.json`). Nothing of a deployment lives in the repository.

Everything is a thin, explicit wrapper around `docker compose` (the exact command is printed with -v), so what you see in the compose file is
what runs. The API itself is `atun serve --http` inside the container; this module never runs it in this process."""
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from atun.config import atun_home

BASE, NOGPU = "docker-compose.yml", "docker-compose.nogpu.yml"


def server_dir() -> Path:
    """The templates (docker-compose.yml, Dockerfile...): ATUN_SERVER_DIR, else the `server/` folder next to the atun package (a source checkout)."""
    env = os.environ.get("ATUN_SERVER_DIR")
    root = Path(__file__).resolve().parents[2]
    d = Path(env).expanduser() if env else next((c for c in (root / "server", root / "atun-server") if (c / BASE).is_file()), root / "server")
    if not (d / BASE).is_file():
        raise SystemExit(f"cannot find the server files ({d / BASE}). Run from a source checkout or set ATUN_SERVER_DIR=/path/to/server")
    return d


def server_home() -> Path:
    """Where YOUR server configuration lives: ATUN_SERVER_HOME, else ~/.atun/server/ (outside the repository, owner-only)."""
    env = os.environ.get("ATUN_SERVER_HOME")
    return Path(env).expanduser() if env else atun_home() / "server"


DEFAULT_MCP = '{\n  "mcpServers": {}\n}\n'


def ensure_home(home: Path, templates: Optional[Path] = None, say: Callable[[str], None] = lambda m: None) -> Path:
    """Create ~/.atun/server/ (owner-only) with an empty `.env` and `mcp.json` when they are missing. A `.env` or `config/mcp.json` an older version left
    inside the checkout is COPIED here once (never deleted), so an existing server keeps its settings."""
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    env, mcp = home / ".env", home / "mcp.json"
    if not env.exists():
        old = templates / ".env" if templates else None
        if old is not None and old.is_file():
            env.write_text(old.read_text())
            say(f"copied the settings from {old} to {env}: they live there from now on (delete the old file when you like)")
        else:
            env.write_text("")
        os.chmod(env, 0o600)
    if not mcp.exists():
        old = templates / "config" / "mcp.json" if templates else None
        mcp.write_text(old.read_text() if old is not None and old.is_file() else DEFAULT_MCP)
        os.chmod(mcp, 0o600)
    return home


def compose_cmd(d: Path, no_gpu: bool = False, profile: str = "", home: Optional[Path] = None) -> List[str]:
    cmd = ["docker", "compose", "--project-directory", str(d), "-f", str(d / BASE)]
    if home is not None:
        cmd += ["--env-file", str(home / ".env")]                       # the values the compose file interpolates come from YOUR folder
    if no_gpu:
        cmd += ["-f", str(d / NOGPU)]
    if profile:
        cmd += ["--profile", profile]
    return cmd


def _run(cmd: List[str], verbose: bool, capture: bool = False, check: bool = False) -> subprocess.CompletedProcess:
    if verbose:
        print("+ " + " ".join(cmd), file=sys.stderr)
    return subprocess.run(cmd, text=True, capture_output=capture, check=check)


def _need_docker() -> None:
    if not shutil.which("docker"):
        raise SystemExit("docker is not installed or not on PATH")


# The settings a person may want to change, with the defaults docker-compose.yml uses (a value in ~/.atun/server/.env wins).
SETTINGS: Dict[str, str] = {
    "ATUN_HF_MODEL": "hf.co/huihui-ai/Huihui-Qwen3.8-27B-abliterated-GGUF:Q6_K",
    "ATUN_MODEL": "atun-qwen3.8",
    "ATUN_MODELS_DIR": "/atun/models",
    "ATUN_NUM_CTX": "32768",
    "ATUN_ALLOWED_HOSTS": "localhost,127.0.0.1",
    "ATUN_REMOTE_EXEC": "0",
    "OLLAMA_KEEP_ALIVE": "24h",
    "BIND_PORT": "8765",
}
MIN_FREE_GB = 30


def read_env(d: Path) -> Dict[str, str]:
    """The settings in <d>/.env (d = the server home, ~/.atun/server)."""
    out: Dict[str, str] = {}
    f = d / ".env"
    if f.is_file():
        for line in f.read_text().splitlines():
            m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^#]*?)\s*(?:#.*)?$", line)
            if m:
                out[m.group(1)] = m.group(2).strip().strip("'\"")
    return out


def effective(d: Path) -> Dict[str, str]:
    env = read_env(d)
    return {k: env.get(k, v) for k, v in SETTINGS.items()}


def set_env(d: Path, key: str, value: str) -> None:
    """Write KEY=VALUE into <d>/.env (the server home; created owner-only; it may hold secrets for MCP servers)."""
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or "\n" in value:
        raise SystemExit(f"bad setting name or value: {key!r}")
    f = d / ".env"
    lines = f.read_text().splitlines() if f.is_file() else []
    new = f"{key}={value}"
    for i, line in enumerate(lines):
        if re.match(rf"\s*{re.escape(key)}\s*=", line):
            lines[i] = new
            break
    else:
        lines.append(new)
    f.write_text("\n".join(lines) + "\n")
    os.chmod(f, 0o600)


Check = Tuple[Optional[bool], str]                 # (True ok | False blocking problem | None note, text)


def preflight(d: Path, no_gpu: bool = False, runner: Callable = _run, disk: Optional[Callable] = None, port_free: Optional[Callable[[int], bool]] = None) -> List[Check]:
    """What must be true before `up`, each with the fix; False entries stop `up` (use --no-check to skip)."""
    out: List[Check] = []
    info = runner(["docker", "info", "--format", "{{json .Runtimes}}"], False, capture=True)
    if info.returncode != 0:
        return [(False, "Docker daemon is not reachable: start it (sudo systemctl start docker) and make sure your user may use it")]
    out.append((True, "Docker is running"))
    comp = runner(["docker", "compose", "version"], False, capture=True)
    out.append((comp.returncode == 0, "docker compose is available" if comp.returncode == 0 else "docker compose (v2) is missing: install the docker-compose-plugin"))
    if not no_gpu:
        has = "nvidia" in (info.stdout or "")
        out.append((has, "NVIDIA container runtime is registered" if has else
                    "NVIDIA container runtime not found: install nvidia-container-toolkit and run `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker` (or use --no-gpu)"))
    cfg = effective(d)
    models = Path(cfg["ATUN_MODELS_DIR"])
    present = (models / "models" / "manifests").is_dir()
    probe = models
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free = (disk or shutil.disk_usage)(probe).free / 1e9
    if present:
        out.append((True, f"model folder {models} exists ({free:.0f} GB free): no download needed if the model is in it"))
    else:
        out.append((free >= MIN_FREE_GB, f"{free:.0f} GB free for the model in {models}" + ("" if free >= MIN_FREE_GB else f": need about {MIN_FREE_GB} GB for the first download")))
    port = int(cfg["BIND_PORT"])

    def _free(p: int) -> bool:
        with socket.socket() as sk:
            return sk.connect_ex(("127.0.0.1", p)) != 0
    free_port = (port_free or _free)(port)
    if free_port:
        out.append((True, f"port {port} is free"))
    else:
        ours = health(port) == "ok"
        out.append((True if ours else False, f"port {port} is in use by the atun API already (fine, `up` will update it)" if ours else
                    f"port {port} is used by something else: stop it or change BIND_PORT (atun server config set BIND_PORT 8766)"))
    return out


def health(port: int = 8765) -> str:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as r:
            return "ok" if r.read() == b"ok" else "unexpected answer"
    except Exception as e:
        return f"not answering ({type(e).__name__})"


def run(action: str, rest: Optional[List[str]] = None, detach: bool = True, build: bool = False, no_gpu: bool = False, follow: bool = False,
        tail: int = 100, service: str = "", verbose: bool = False, runner: Callable = _run, check: bool = True) -> int:
    _need_docker()
    d = server_dir()
    home = ensure_home(server_home(), d, lambda m: print("  " + m, file=sys.stderr))
    os.environ["ATUN_SERVER_HOME"] = str(home)                 # the compose file reads its .env and mcp.json from here
    rest = rest or []
    c = compose_cmd(d, no_gpu, home=home)
    if action in ("up", "update", "check"):
        if check or action == "check":
            results = preflight(home, no_gpu, runner)
            for ok, text in results:
                print(("  ok  " if ok else "  !!  " if ok is False else "  --  ") + text)
            if any(ok is False for ok, _ in results):
                print("\nFix the lines marked !! first." + ("" if action == "check" else " (atun server up --no-check skips this check)"), file=sys.stderr)
                return 1
            if action == "check":
                return 0
    if action in ("up", "update"):
        cmd = c + ["up"] + (["-d"] if detach or action == "update" else []) + (["--build"] if build or action == "update" else [])
        rc = runner(cmd, verbose).returncode
        if rc == 0 and detach:
            print("started (the first run downloads the model: atun server logs -f model-init).\n"
                  "Create your user:  atun server token create NAME --scope read      (shown once; until then every request is rejected)\n"
                  "Logs: atun server logs -f    Status: atun server status    Stop: atun server down")
        return rc
    if action == "down":
        return runner(c + ["down"], verbose).returncode                    # volumes (models, tokens, sessions) are kept
    if action == "restart":
        return runner(c + ["restart"] + ([service] if service else []), verbose).returncode
    if action == "build":
        return runner(c + ["build"], verbose).returncode
    if action == "logs":
        try:
            return runner(c + ["logs", "--tail", str(tail)] + (["-f"] if follow else []) + ([service] if service else []), verbose).returncode
        except KeyboardInterrupt:                              # Ctrl+C is how you leave `logs -f`: not an error, no traceback
            return 0
    if action == "status":
        rc = runner(c + ["ps", "--all"], verbose).returncode
        print(f"\nAPI health on this host: {health()}")
        return rc
    if action == "token":
        if not rest or rest[0] not in ("create", "list", "revoke"):
            print("usage: atun server token create NAME [--scope read|exec ...] [--days N] | list | revoke NAME", file=sys.stderr)
            return 2
        return runner(c + ["run", "--rm", "--no-deps", "-T", "atun", "atun", "token", *rest], verbose).returncode
    if action == "config":
        if not rest:
            env = read_env(home)
            for k, v in effective(home).items():
                print(f"{k}={v}" + ("" if k in env else "   (default)"))
            print(f"\nChange one:  atun server config set KEY VALUE   then   atun server up -d     (file: {home / '.env'}; MCP servers: {home / 'mcp.json'})")
            return 0
        if rest[0] == "set" and len(rest) == 3:
            set_env(home, rest[1], rest[2])
            print(f"{rest[1]}={rest[2]} saved in {home / '.env'}. Apply it with:  atun server up -d" + ("   (downloads the new model once)" if rest[1] in ("ATUN_HF_MODEL", "ATUN_MODEL") else ""))
            return 0
        print("usage: atun server config            show the settings\n       atun server config set KEY VALUE", file=sys.stderr)
        return 2
    if action == "pull-model":                                              # `up` already downloads on the first run; this forces a fresh download
        return runner(c + ["run", "--rm", "-e", "FORCE=1", "model-init"], verbose).returncode
    print(f"unknown action {action!r}", file=sys.stderr)
    return 2
