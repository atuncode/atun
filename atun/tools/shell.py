"""Shell execution through the permission gate, and test-command detection."""
import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Optional

from langchain_core.tools import tool

from atun.code.errors import enrich
from atun.config import get_settings
from atun.runtime.session import Session
from atun.security.gate import authorize
from atun.security.permissions import ALLOW, classify
from atun.security.redact import child_env, redact
from atun.security.sandbox import IS_WIN, _kill_tree
from atun.tools.clouddiag import add_diagnosis
from atun.tools.common import MAX_TOOL_CHARS
from atun.tools.common import cut as _cut


def gated_run(sess: Session, command: str, label: Optional[str] = None, context_root: Optional[Path] = None, why: str = "") -> str:
    """Run a shell command through the permission policy. Returns '[exit N]\\n<output + source context>'.
    `label` is what the user sees for composite commands; `context_root` is where error locations are looked up."""
    msg, by = authorize(sess, command, why)
    if msg:
        return msg
    sess.on_event(label or f"$ {command}")
    if classify(command)[0] != ALLOW:                 # anything that is not read-only may change the user's files
        sess.before_mutation()
    out = redact(_execute(sess, command, context_root))
    sess.log("shell", command=command, approved_by=by, exit=exit_code(out))
    return out


INSTALLS = re.compile(r"\b(apt(?:-get)?|dnf|yum|zypper|apk|pacman|brew|snap)\s+(?:-\S+\s+)*(install|upgrade|update|dist-upgrade|add)\b|"
                      r"\b(pip3?|uv|poetry|npm|yarn|pnpm|cargo|bundle|composer)\s+(?:-\S+\s+)*(install|add|ci|fetch|build)\b|\bpython3?\s+-m\s+pip\s+install\b|"
                      r"\bdocker\s+(build|pull|compose)\b|\bplaywright\s+install\b|\bgo\s+(build|get|mod)\b|\b(mvn|gradle)\b")
TESTS = re.compile(r"\b(pytest|tox|nox)\b|\b(npm|yarn|pnpm)\s+(run\s+)?(test|build)\b|\b(go|cargo)\s+test\b|\bmake\b|\bctest\b")


def command_timeout(command: str, base: float) -> float:
    """Seconds a command may run in the foreground: installs and builds are slow by nature (30 min), test suites too (15 min); the rest use
    the normal limit. A timeout kills the command half way, which for a package manager leaves a locked, half-installed system."""
    if INSTALLS.search(command):
        return max(base, 1800.0)
    if TESTS.search(command):
        return max(base, 900.0)
    return base


def _execute(sess: Session, command: str, context_root: Optional[Path] = None) -> str:
    """Run in the session's persistent bash (cd/export/activate carry over); one-shot where bash is unavailable."""
    try:
        sh = sess.shell
    except RuntimeError as e:                         # e.g. jail=bwrap demanded but bubblewrap is missing
        return f"DENIED: {e}"
    if sh is None:
        return _run(command, sess.cwd or sess.root)
    s = get_settings()
    before = sess.cwd
    limit = command_timeout(command, s.shell_timeout)
    r = sh.run(command, timeout=limit, on_line=lambda line: sess.progress({"type": "tool_output", "line": line}))
    notes = []
    sess.cwd = r.cwd
    if sess.jail_mode != "off" and not sess.scope().allows(r.cwd, "read"):
        sh.run(f"cd {shlex.quote(str(sess.root))}")  # a dynamic cd (e.g. `cd $(...)`) escaped the scan: undo it
        sess.cwd = sess.root
        notes.append("[the shell was moved back to the project: that directory is outside the jail]")
    if r.restarted and sh.runs > 1:
        notes.append("[a fresh shell was started: variables exported by earlier commands are gone]")
    if sess.cwd != before or (sess.cwd and sess.cwd != sess.root):
        notes.append(f"[cwd: {sess.rel(sess.cwd) if sess.cwd else sess.root}]")
        notes.append(f"[relative paths start at that cwd, not at the project root {sess.root}]")
    head = (f"[TIMEOUT after {limit:.0f}s: the command was killed while still running. For something this slow, start it with bg_start and "
            f"follow it with bg_logs / bg_status instead of waiting for it here]\n") if r.timed_out else f"[exit {r.code}]\n"
    body = _cut(r.output.strip("\n"), MAX_TOOL_CHARS)
    if r.code != 0 or r.timed_out:
        body = enrich(body, context_root or sess.root)
    return head + body + ("\n" + "\n".join(notes) if notes else "")


def exit_code(result: str) -> Optional[int]:
    m = re.match(r"\[exit (-?\d+)\]", result)
    return int(m.group(1)) if m else None


def _run(command: str, cwd: Path) -> str:
    s = get_settings()
    kw = {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if IS_WIN else {"start_new_session": True}
    # No stale .pyc: same-size edits within one second would otherwise be ignored by Python (mtime has 1s precision).
    env = {**child_env(), "PYTHONDONTWRITEBYTECODE": "1"}
    p = subprocess.Popen(command, shell=True, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", **kw)
    try:
        out, _ = p.communicate(timeout=s.shell_timeout)
        head = f"[exit {p.returncode}]\n"
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        out, _ = p.communicate()
        head = f"[TIMEOUT after {s.shell_timeout}s]\n"
    out = _cut(out or "", MAX_TOOL_CHARS)
    return head + enrich(out, cwd) if p.returncode not in (0,) or "TIMEOUT" in head else head + out


def _js_test_command(root: Path) -> str:
    """What checks a JavaScript/TypeScript project: its own `test` script (unless it is npm's placeholder), vitest, jest, else the build or a type check."""
    try:
        pkg = json.loads((root / "package.json").read_text(errors="replace"))
    except (OSError, ValueError):
        pkg = {}
    scripts = pkg.get("scripts") or {}
    deps = {**(pkg.get("devDependencies") or {}), **(pkg.get("dependencies") or {})}
    t = str(scripts.get("test", ""))
    if t and "no test specified" not in t:
        return "npm test --silent"
    if "vitest" in deps or any((root / f).exists() for f in ("vitest.config.ts", "vitest.config.js", "vitest.config.mts")):
        return "npx --no-install vitest run"
    if "jest" in deps or any((root / f).exists() for f in ("jest.config.js", "jest.config.ts")):
        return "npx --no-install jest"
    if "build" in scripts:
        return "npm run build"                                   # no tests yet: a build still catches type and syntax errors
    return "npx --no-install tsc --noEmit" if (root / "tsconfig.json").exists() else "npm test --silent"


MARKERS = ("package.json", "pyproject.toml", "pytest.ini", "setup.py", "go.mod", "Cargo.toml", "pom.xml", "Makefile", "composer.json", "Gemfile")


def project_dir(start: Path) -> Optional[Path]:
    """The nearest folder at or above `start` that looks like a project (a manifest or build file); never above the home folder."""
    p = Path(start)
    p = p if p.is_dir() else p.parent
    home = Path.home()
    for d in (p, *p.parents):
        if any((d / m).exists() for m in MARKERS):
            return d
        if d == home or d == d.parent:
            break
    return None


def with_cd(sess: Session, base: Path, cmd: str) -> str:
    """`cmd` as it must be typed in the shell's CURRENT folder so that it runs in `base` (the persistent shell may have moved with an earlier `cd`)."""
    here = Path(sess.cwd or sess.root)
    return cmd if not cmd or Path(base).resolve() == here.resolve() else f"cd {shlex.quote(str(base))} && {cmd}"


def detect_test_command(root: Path) -> str:
    has = lambda *n: any((root / x).exists() for x in n)
    mk = root / "Makefile"
    py_tests = any(any(root.glob(g)) for g in ("test_*.py", "*_test.py", "*/test_*.py", "*/*_test.py", "tests/**/*.py"))
    if py_tests or has("pytest.ini", "tox.ini", "conftest.py") or (
            has("pyproject.toml") and "pytest" in (root / "pyproject.toml").read_text(errors="ignore")):
        for venv in (".venv", "venv"):
            if (root / venv / "bin" / "python").exists():
                return f"{venv}/bin/python -m pytest -q -x"          # the project's own libraries, not the system Python
        return "python -m pytest -q -x"
    if has("go.mod"):
        return "go test ./..."
    if has("Cargo.toml"):
        return "cargo test"
    if has("package.json"):
        return _js_test_command(root)
    if mk.exists() and re.search(r"^test:", mk.read_text(errors="ignore"), re.M):
        return "make test"
    if has("t") and any((root / "t").glob("*.t")):
        return "prove -lr t"
    if has("pom.xml"):
        return "mvn -q test"
    return ""


def make_shell_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def run_shell(command: str) -> str:
        """Run a shell command in the project: builds, git, aws/gcloud/terraform. Read-only commands run at once; others need approval."""
        return add_diagnosis(command, gated_run(sess, command))        # a failing aws/gcloud/terraform command gets its usual cause

    @tool
    @hooked
    def run_tests(command: str = "") -> str:
        """Run the project's tests/build (auto-detected unless `command` is given). Run it after every change."""
        base = project_dir(sess.cwd or sess.root) or Path(sess.root)       # where the work is: the shell may have moved into a sub-project
        cmd = command.strip() or with_cd(sess, base, detect_test_command(base))
        if not cmd:
            return "no test command detected. Pass `command` (e.g. 'pytest -q') or ask the user."
        return gated_run(sess, cmd)

    return [run_tests, run_shell]
