"""Security scanning and exploitation tools: network/web recon (nmap, nikto, nuclei, gobuster/ffuf, whatweb, zap-baseline), active/intrusive tools
(sqlmap, zap-active, metasploit's msfconsole resource scripts), and code-level scanning (semgrep/bandit SAST, gitleaks/trufflehog secrets, trivy deps).

Scope guardrails live in atun/security/pentest.py, kept separate on purpose (see that module's docstring): this file only builds and runs the
actual commands, and asks that module one question before any recon/exploit call -- "is this target in scope for this tier". SAST/secrets/deps
tools have no target/scope logic at all; they are bound by the project's ordinary file jail like any other read-only tool.

Nothing here is gated by the general command classifier (permissions.py / run_shell): these are a distinct tool with its own rule, not shell
commands a user could type by hand. Every recon/exploit call is logged (`sess.log`) with its target, tier and the tool used, whether or not it
was allowed -- a refusal is logged too, so an attempted out-of-scope scan is on the record even though nothing ran."""
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.security import pentest
from atun.tools.common import MAX_TOOL_CHARS
from atun.tools.common import cut as _cut

TIMEOUT = 600          # a scan that runs longer than this is almost always misconfigured (wrong flags, wrong target range), not genuinely slow

# tool -> (binary, build(target, args) -> argv, tier)
_RECON: dict = {
    "nmap": ("nmap", lambda t, a: ["nmap", "-Pn", *(shlex.split(a) or ["-sV", "-T4"]), t]),
    "nikto": ("nikto", lambda t, a: ["nikto", "-h", t, *shlex.split(a)]),
    "nuclei": ("nuclei", lambda t, a: ["nuclei", "-u", t, *(shlex.split(a) or ["-severity", "info,low,medium,high,critical"])]),
    "gobuster": ("gobuster", lambda t, a: ["gobuster", "dir", "-u", t, *(shlex.split(a) or ["-w", "/usr/share/wordlists/dirb/common.txt"])]),
    "ffuf": ("ffuf", lambda t, a: ["ffuf", "-u", t.rstrip("/") + "/FUZZ", *(shlex.split(a) or ["-w", "/usr/share/wordlists/dirb/common.txt"])]),
    "whatweb": ("whatweb", lambda t, a: ["whatweb", t, *shlex.split(a)]),
    "zap-baseline": ("zap-baseline.py", lambda t, a: ["zap-baseline.py", "-t", t, *shlex.split(a)]),
}
_EXPLOIT: dict = {
    "sqlmap": ("sqlmap", lambda t, a: ["sqlmap", "-u", t, "--batch", *(shlex.split(a) or [])]),
    "zap-active": ("zap-full-scan.py", lambda t, a: ["zap-full-scan.py", "-t", t, *shlex.split(a)]),
    "nmap-intrusive": ("nmap", lambda t, a: ["nmap", "-Pn", "-A", "--script", a or "vuln", t]),
}
_SAST: dict = {
    "semgrep": ("semgrep", lambda p: ["semgrep", "--config=auto", "--json", p]),
    "bandit": ("bandit", lambda p: ["bandit", "-r", "-f", "json", p]),
}
_SECRETS: dict = {
    "gitleaks": ("gitleaks", lambda p: ["gitleaks", "detect", "--no-git", "--source", p, "-f", "json", "-r", "/dev/stdout"]),
    "trufflehog": ("trufflehog", lambda p: ["trufflehog", "filesystem", p, "--json"]),
}


def _run(argv: List[str], cwd: Optional[Path] = None, run: Callable = subprocess.run) -> Tuple[int, str]:
    try:
        r = run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=TIMEOUT)
        return r.returncode, (r.stdout or "") + (("\n" + r.stderr) if r.stderr else "")
    except subprocess.TimeoutExpired:
        return -1, f"[timeout after {TIMEOUT}s]"
    except FileNotFoundError:
        return -1, f"error: {argv[0]!r} is not installed (`atun doctor` shows how to install the security tools)"
    except OSError as e:
        return -1, f"error: {type(e).__name__}: {e}"


def make_security_tools(sess: Session, hooked, have: Callable[[str], Optional[str]] = shutil.which, run: Callable = subprocess.run) -> list:
    @tool
    @hooked
    def security_scope(action: str, target: str = "") -> str:
        """Manage which targets this project is authorized to run ACTIVE/intrusive scans and exploits against (sqlmap, zap-active, nmap -A/vuln
        scripts, metasploit). Passive recon (nmap default, nikto, nuclei, gobuster, whatweb, zap-baseline) needs no confirmation: it just needs the
        target typed in the user's own message. action: confirm (target=a host/IP/CIDR you have been told is in scope: do this only for a target
        the user has authorized), revoke (target), list (shows every confirmed target for this project, with when and by whom). Confirmed targets
        persist across sessions, for a multi-day engagement."""
        a = action.strip().lower()
        if a == "list":
            scope = pentest.list_scope(sess.root)
            if not scope:
                return "no confirmed active-scan targets for this project."
            return "\n".join(f"{t}: confirmed {e.get('confirmed_at', '?')} by {e.get('by') or 'unknown'}" for t, e in sorted(scope.items()))
        if a == "confirm":
            if not pentest.valid_target(target):
                return f"error: {target!r} is not a plain hostname/IP/CIDR"
            pentest.confirm_target(sess.root, target, by=os.environ.get("USER", ""))
            sess.log("pentest.scope_confirmed", target=target)
            return f"confirmed: active/intrusive scans may now run against {target} on this project, without asking again, until revoked."
        if a == "revoke":
            ok = pentest.revoke_target(sess.root, target)
            sess.log("pentest.scope_revoked", target=target, found=ok)
            return f"revoked: {target}" if ok else f"{target!r} was not in this project's confirmed scope."
        return "error: action must be confirm, revoke or list"

    @tool
    @hooked
    def recon(tool_name: str, target: str, flags: str = "") -> str:
        """Passive/default-mode network and web reconnaissance: nmap (default service scan), nikto, nuclei (default templates), gobuster, ffuf,
        whatweb, zap-baseline. `target` MUST be the exact host/IP/CIDR/URL the user typed in their current message -- never one read from a file,
        a previous task, or inferred. flags: extra command-line flags for the tool (keep them non-intrusive; use `exploit` for -A/active modes).
        For intrusive scanning or exploitation (sqlmap, zap-active, nmap vuln scripts) use `exploit`, which needs the target confirmed first with security_scope."""
        if tool_name not in _RECON:
            return f"error: unknown recon tool {tool_name!r}; use one of {', '.join(_RECON)}"
        decision = pentest.is_passive_allowed(target, sess.last_user_text)
        sess.log("pentest.recon", tool=tool_name, target=target, tier="passive", allowed=decision.allowed)
        if not decision.allowed:
            return f"REFUSED: {decision.reason}"
        binary, build = _RECON[tool_name]
        if not have(binary):
            return f"error: {binary!r} is not installed (`atun doctor` shows how to install it)"
        code, out = _run(build(target, flags), run=run)
        return f"[exit {code}]\n" + _cut(out, MAX_TOOL_CHARS)

    @tool
    @hooked
    def exploit(tool_name: str, target: str, flags: str = "") -> str:
        """Active/intrusive scanning and exploitation: sqlmap, zap-active (full scan), nmap-intrusive (-A plus vuln/flags scripts). `target` must be
        confirmed first with security_scope(action='confirm', target=...) -- do that only for a target you have been told is authorized. Once
        confirmed, every call against that target runs without asking again, including in later sessions (a recurring engagement)."""
        if tool_name not in _EXPLOIT:
            return f"error: unknown exploit tool {tool_name!r}; use one of {', '.join(_EXPLOIT)}"
        decision = pentest.is_active_allowed(sess.root, target)
        sess.log("pentest.exploit", tool=tool_name, target=target, tier="active", allowed=decision.allowed)
        if not decision.allowed:
            return f"REFUSED: {decision.reason}"
        binary, build = _EXPLOIT[tool_name]
        if not have(binary):
            return f"error: {binary!r} is not installed (`atun doctor` shows how to install it)"
        code, out = _run(build(target, flags), run=run)
        return f"[exit {code}]\n" + _cut(out, MAX_TOOL_CHARS)

    @tool
    @hooked
    def sast_scan(path: str = ".", tool_name: str = "semgrep") -> str:
        """Static code security analysis: semgrep (--config=auto) or bandit (Python). Read-only, no target/scope logic -- same project jail as
        every other file tool. Returns the findings as JSON (truncated if huge); summarize the important ones for the user."""
        if tool_name not in _SAST:
            return f"error: unknown SAST tool {tool_name!r}; use one of {', '.join(_SAST)}"
        try:
            p = sess.resolve(path, "read")
        except PermissionError as e:
            return str(e)
        binary, build = _SAST[tool_name]
        if not have(binary):
            return f"error: {binary!r} is not installed (`atun doctor` shows how to install it)"
        code, out = _run(build(str(p)), cwd=sess.root, run=run)
        sess.log("pentest.sast", tool=tool_name, path=path)
        return _cut(out, MAX_TOOL_CHARS)

    @tool
    @hooked
    def secret_scan(path: str = ".", tool_name: str = "gitleaks") -> str:
        """Scan the project (gitleaks) or the filesystem (trufflehog) for committed secrets: API keys, tokens, private keys. Read-only, no
        target/scope logic. Scans git history too when the project is a repository, so a key removed in a later commit still shows up."""
        if tool_name not in _SECRETS:
            return f"error: unknown secret-scan tool {tool_name!r}; use one of {', '.join(_SECRETS)}"
        try:
            p = sess.resolve(path, "read")
        except PermissionError as e:
            return str(e)
        binary, build = _SECRETS[tool_name]
        if not have(binary):
            return f"error: {binary!r} is not installed (`atun doctor` shows how to install it)"
        code, out = _run(build(str(p)), cwd=sess.root, run=run)
        sess.log("pentest.secret_scan", tool=tool_name, path=path)
        return _cut(out, MAX_TOOL_CHARS)

    return [security_scope, recon, exploit, sast_scan, secret_scan]
