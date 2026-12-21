"""Run generated code in a throwaway workspace with timeout + resource limits.

This is NOT a security boundary. It limits runaway CPU/memory/output and (optionally) network, so a
buggy generated script can't hang or flood the machine. For untrusted code use a container/VM.
"""
import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from atun.config import get_settings

MAX_OUTPUT_CHARS = 8000
IS_WIN = sys.platform == "win32"
if not IS_WIN:
    import resource  # POSIX only (Linux/macOS)


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    phase: str = "run"  # "syntax" | "run"

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def summary(self) -> str:
        parts = [f"phase={self.phase} exit_code={self.exit_code} timed_out={self.timed_out}"]
        if self.stdout:
            parts.append(f"--- stdout ---\n{self.stdout}")
        if self.stderr:
            parts.append(f"--- stderr ---\n{self.stderr}")
        return "\n".join(parts)


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    half = MAX_OUTPUT_CHARS // 2
    return text[:half] + f"\n...[{len(text) - MAX_OUTPUT_CHARS} chars truncated]...\n" + text[-half:]


def _set_limit(name: str, value: int):
    """Best-effort rlimit: macOS rejects some (e.g. RLIMIT_AS/NPROC); never fail the run for that."""
    lim = getattr(resource, name, None)
    if lim is None:
        return
    try:
        resource.setrlimit(lim, (value, value))
    except (ValueError, OSError):
        pass


def _limits(timeout: int, mem_mb: int):
    def apply():
        os.setsid()
        _set_limit("RLIMIT_CPU", timeout + 5)
        _set_limit("RLIMIT_FSIZE", 50 * 1024 * 1024)
        if mem_mb > 0 and sys.platform.startswith("linux"):  # RLIMIT_AS is unreliable on macOS
            _set_limit("RLIMIT_AS", mem_mb * 1024 * 1024)
    return apply


def _kill_tree(proc: "subprocess.Popen"):
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def execute(argv: list, cwd: Path, stdin: Optional[str] = None, timeout: Optional[int] = None,
            phase: str = "run", mem_limit: bool = True, extra_env: Optional[dict] = None) -> ExecResult:
    s = get_settings()
    timeout = timeout or s.run_timeout
    if s.no_network and sys.platform.startswith("linux") and shutil.which("unshare"):
        argv = ["unshare", "-r", "-n", *argv]
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    env.update(extra_env or {})
    if IS_WIN:  # Python/Perl on Windows need these to start
        for k in ("SYSTEMROOT", "TEMP", "TMP", "PATHEXT", "USERPROFILE"):
            if k in os.environ:
                env[k] = os.environ[k]
        spawn: Dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    else:
        spawn = {"preexec_fn": _limits(timeout, s.mem_limit_mb if mem_limit else 0)}
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", **spawn,
        )
    except FileNotFoundError:
        return ExecResult(127, "", f"command not found: {argv[0]} (is it installed and on PATH?)", False, phase)
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
        return ExecResult(proc.returncode, _truncate(out), _truncate(err), False, phase)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        out, err = proc.communicate()
        return ExecResult(-9, _truncate(out or ""), _truncate((err or "") + f"\nTIMEOUT after {timeout}s"),
                          True, phase)


def build_and_run(lang, run_dir: Path, stdin: Optional[str] = None) -> ExecResult:
    """syntax check -> build -> run, for any registry language. Stops at the first failing phase."""
    from atun.code.languages import EXE, expand

    s = get_settings()
    src = lang.src_name
    binpath = str(Path(run_dir) / f"main{EXE}")
    cache = Path.home() / ".cache" / "atun"
    env = {"GOCACHE": str(cache / "go"), "CARGO_HOME": str(cache / "cargo"),
           "RUSTUP_HOME": str(Path.home() / ".rustup"), **lang.env}
    if not lang.available:
        return ExecResult(127, "", f"{lang.tool} is not installed; cannot run {lang.name}", False, "setup")
    if lang.check:
        r = execute(expand(lang.check, src, binpath), run_dir, phase="syntax", mem_limit=lang.mem_limit, extra_env=env)
        if not r.ok:
            return r
    if lang.build:
        r = execute(expand(lang.build, src, binpath), run_dir, phase="build", timeout=max(s.run_timeout, 120),
                    mem_limit=False, extra_env=env)
        if not r.ok:
            return r
    return execute(expand(lang.run, src, binpath), run_dir, stdin=stdin, phase="run",
                   mem_limit=lang.mem_limit, extra_env=env)
