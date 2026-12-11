"""Background process manager: run servers/watchers (python, node, next, ...), read their logs, stop them.

Each process runs in its own process group with stdout+stderr going to a log file, so the agent can poll output
without blocking. Everything is stopped when the session ends.
"""
import os
import re
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from atun.security.redact import child_env, redact

IS_WIN = os.name == "nt"
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MAX_PROCS = 8


@dataclass
class BgProc:
    name: str
    command: str
    cwd: str
    log: Path
    popen: subprocess.Popen
    started: float = field(default_factory=time.time)

    @property
    def pid(self) -> int:
        return self.popen.pid

    @property
    def returncode(self) -> Optional[int]:
        return self.popen.poll()


class ProcessManager:
    def __init__(self, log_dir: Path):
        self.log_dir = Path(log_dir)
        self.procs: Dict[str, BgProc] = {}

    def start(self, name: str, command: str, cwd: Path, env_extra: Optional[dict] = None) -> BgProc:
        name = re.sub(r"[^A-Za-z0-9_.-]", "-", name or "proc")[:40] or "proc"
        if name in self.procs and self.procs[name].returncode is None:
            raise ValueError(f"'{name}' is already running (pid {self.procs[name].pid}); stop it first or pick another name")
        if sum(1 for p in self.procs.values() if p.returncode is None) >= MAX_PROCS:
            raise ValueError(f"too many background processes (max {MAX_PROCS})")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log = self.log_dir / f"{name}.log"
        fh = open(log, "wb")
        env = {**child_env(), "PYTHONUNBUFFERED": "1", "NO_COLOR": "1", "FORCE_COLOR": "0", "BROWSER": "none",
               "PYTHONDONTWRITEBYTECODE": "1", **(env_extra or {})}
        kw = {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if IS_WIN else {"start_new_session": True}
        p = subprocess.Popen(command, shell=True, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=fh,
                             stderr=subprocess.STDOUT, **kw)
        fh.close()
        bp = BgProc(name, command, str(cwd), log, p)
        self.procs[name] = bp
        return bp

    def get(self, name: str) -> BgProc:
        if name not in self.procs:
            raise KeyError(f"no such process '{name}'. Running: {', '.join(self.procs) or '(none)'}")
        return self.procs[name]

    def tail(self, name: str, lines: int = 60, grep: str = "") -> str:
        bp = self.get(name)
        try:
            data = bp.log.read_bytes()[-65536:].decode("utf-8", "replace")
        except OSError:
            return "(no log yet)"
        out = _ANSI.sub("", data).splitlines()
        if grep:
            rx = re.compile(grep, re.I)
            out = [l for l in out if rx.search(l)]
        text = "\n".join(out[-max(lines, 1):])
        state = "running" if bp.returncode is None else f"EXITED with code {bp.returncode}"
        return redact(f"[{name}: {state}]\n{text or '(no output yet)'}")

    def status(self) -> List[dict]:
        return [{"name": p.name, "pid": p.pid, "running": p.returncode is None, "exit": p.returncode,
                 "uptime_s": round(time.time() - p.started), "command": p.command, "log": str(p.log)}
                for p in self.procs.values()]

    def stop(self, name: str, grace: float = 5.0) -> str:
        bp = self.get(name)
        if bp.returncode is not None:
            return f"{name} already exited ({bp.returncode})"
        try:
            if IS_WIN:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(bp.pid)], capture_output=True)
            else:
                os.killpg(bp.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            pass
        end = time.time() + grace
        while bp.returncode is None and time.time() < end:
            time.sleep(0.1)
        if bp.returncode is None and not IS_WIN:
            try:
                os.killpg(bp.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            bp.popen.wait(timeout=5)
        return f"stopped {name}"

    def stop_all(self) -> None:
        for n in list(self.procs):
            try:
                self.stop(n, grace=2.0)
            except Exception:
                pass

    def wait_port(self, port: int, timeout: float = 20.0, name: str = "", host: str = "127.0.0.1") -> bool:
        """Poll until something accepts connections on host:port (or the named process dies / timeout)."""
        end = time.time() + timeout
        while time.time() < end:
            if name and name in self.procs and self.procs[name].returncode is not None:
                return False
            try:
                with socket.create_connection((host, port), timeout=0.5):
                    return True
            except OSError:
                time.sleep(0.3)
        return False
