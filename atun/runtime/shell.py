"""A persistent bash session: `cd`, `export`, functions and `source venv/bin/activate` survive between commands.

Protocol (chosen so that nothing a command does can corrupt it):
  * each command is base64-encoded and run with `eval` INSIDE the long-lived shell, with its own stdin set to /dev/null
    (a `cat` or `read` cannot swallow our command stream; a syntax error cannot swallow the marker line);
  * after it, the shell prints `\\n<MARKER><exit code>:<cwd>\\n`; we read until that line appears;
  * a timeout kills the whole process group and the next command starts a fresh shell in the last known directory
    (exported variables are lost; the result says so);
  * if the command does `exit`, the shell dies, the output so far is returned, and the next command restarts it.
POSIX only (needs bash); callers fall back to one-shot execution elsewhere."""
import base64
import os
import re
import select
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

from atun.security.redact import child_env

MAX_OUTPUT = 400_000          # bytes kept per command; the rest is read (to stay in sync) and dropped


@dataclass
class ShellResult:
    code: int
    output: str
    cwd: Path
    timed_out: bool = False
    restarted: bool = False       # a fresh shell was started for this command (previous exported state is gone)
    truncated: bool = False


def supported() -> bool:
    return os.name == "posix" and shutil.which("bash") is not None


class PersistentShell:
    def __init__(self, cwd: Path, env: Optional[Dict[str, str]] = None, argv_prefix: Optional[List[str]] = None):
        self.cwd = Path(cwd)
        self.env = {**child_env(), "PAGER": "cat", "GIT_PAGER": "cat", "TERM": "dumb", "NO_COLOR": "1",
                    "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", **(env or {})}
        self.prefix = list(argv_prefix or [])
        self.proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self.runs = 0

    # ------------------------------------------------------------------ lifecycle
    def _start(self) -> None:
        self.proc = subprocess.Popen(
            [*self.prefix, "bash", "--noprofile", "--norc"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, cwd=self.cwd, env=self.env, start_new_session=True, bufsize=0)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        for stream in (p.stdin, p.stdout):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    # ------------------------------------------------------------------ one command
    def run(self, command: str, timeout: float = 120, on_line: Optional[Callable[[str], None]] = None) -> ShellResult:
        """Run one command. `on_line` receives each output line as it arrives (live progress); Ctrl+C kills the command and the shell."""
        with self._lock:
            self.runs += 1
            restarted = False
            if not self.alive():
                self.close()
                self._start()
                restarted = True
            assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
            mark = f"__ATUN_{uuid.uuid4().hex}__"
            payload = base64.b64encode(command.encode()).decode()
            line = (f'eval "$(printf %s {payload} | base64 -d)" </dev/null; __rc=$?; '
                    f"printf '\\n{mark}%d:%s\\n' \"$__rc\" \"$PWD\"\n")
            try:
                self.proc.stdin.write(line.encode())
            except (BrokenPipeError, OSError):
                self.close()
                return ShellResult(1, "[the shell had died; it will be restarted for the next command]", self.cwd)
            try:
                return self._read_until(mark, time.time() + timeout, restarted, on_line)
            except KeyboardInterrupt:                        # the user gave up on it: the command must not keep running in the background
                self.close()
                raise

    def _read_until(self, mark: str, deadline: float, restarted: bool, on_line: Optional[Callable[[str], None]] = None) -> ShellResult:
        assert self.proc is not None and self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        pat = re.compile(rb"\n" + re.escape(mark.encode()) + rb"(\d+):([^\n]*)\n")
        buf, truncated, scan_from, emitted = b"", False, 0, 0
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                self.close()
                return ShellResult(-9, self._text(buf) + "\n[TIMEOUT: the shell was killed; the next command starts a fresh "
                                   "shell in the same directory, exported variables are lost]", self.cwd, True, restarted, truncated)
            ready, _, _ = select.select([fd], [], [], min(remaining, 0.5))
            if not ready:
                if self.proc.poll() is not None:
                    break
                continue
            chunk = os.read(fd, 65536)
            if not chunk:                                   # EOF: the shell exited (e.g. the command ran `exit`)
                break
            buf += chunk
            if on_line is not None:                         # complete lines go out as they arrive (never the marker line)
                nl = buf.rfind(b"\n", emitted)
                if nl >= emitted:
                    for raw in buf[emitted:nl].split(b"\n"):
                        text = self._text(raw).rstrip("\r")
                        if text.strip() and "__ATUN_" not in text:
                            try:
                                on_line(text)
                            except Exception:               # a broken progress display must never break the command
                                pass
                    emitted = nl + 1
            m = pat.search(buf, max(scan_from - len(mark) - 16, 0))
            if m:
                out = buf[:m.start()]
                self.cwd = Path(m.group(2).decode(errors="replace"))
                if len(out) > MAX_OUTPUT:
                    out, truncated = out[:MAX_OUTPUT // 2] + b"\n...[output truncated]...\n" + out[-MAX_OUTPUT // 2:], True
                return ShellResult(int(m.group(1)), self._text(out), self.cwd, False, restarted, truncated)
            scan_from = len(buf)
            if len(buf) > MAX_OUTPUT * 4:                   # a flood: keep head and tail only, but keep reading to sync
                buf, truncated = buf[:MAX_OUTPUT] + b"\n...[output truncated]...\n" + buf[-MAX_OUTPUT:], True
                scan_from, emitted = 0, len(buf)
        if self.proc is not None:
            try:                                            # EOF can arrive a moment before the OS records the exit status
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        code = self.proc.poll() if self.proc else 1
        self.close()
        return ShellResult(code if code is not None else 1, self._text(buf) + "\n[the shell exited; it will be restarted for "
                           "the next command]", self.cwd, False, restarted, truncated)

    @staticmethod
    def _text(b: bytes) -> str:
        return b.decode("utf-8", errors="replace")
