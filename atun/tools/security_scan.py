"""Security scanning and exploitation tools: network/web recon (nmap, nikto, nuclei, gobuster/ffuf, whatweb, zap-baseline), active/intrusive tools
(sqlmap, zap-active, metasploit's msfconsole resource scripts), and code-level scanning (semgrep/bandit SAST, gitleaks/trufflehog secrets, trivy deps).

Scope guardrails live in atun/security/pentest.py, kept separate on purpose (see that module's docstring): this file only builds and runs the
actual commands, and asks that module one question before any recon/exploit call -- "is this target in scope for this tier". SAST/secrets/deps
tools have no target/scope logic at all; they are bound by the project's ordinary file jail like any other read-only tool.

Nothing here is gated by the general command classifier (permissions.py / run_shell): these are a distinct tool with its own rule, not shell
commands a user could type by hand. Every recon/exploit call is logged (`sess.log`) with its target, tier and the tool used, whether or not it
was allowed -- a refusal is logged too, so an attempted out-of-scope scan is on the record even though nothing ran."""
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.security import evidence, pentest
from atun.security.redact import is_secret_file
from atun.tools.common import MAX_TOOL_CHARS
from atun.tools.common import cut as _cut

TIMEOUT = 600          # a scan that runs longer than this is almost always misconfigured (wrong flags, wrong target range), not genuinely slow

# tool -> (binary, build(target, args) -> argv, tier)
_RECON: dict = {
    "nmap": ("nmap", lambda t, a: ["nmap", "-Pn", *(shlex.split(a) or ["-sV", "-T4"]), t]),
    "nikto": ("nikto", lambda t, a: ["nikto", "-h", t, *shlex.split(a)]),
    "nuclei": ("nuclei", lambda t, a: ["nuclei", "-u", t, "-exclude-tags", "intrusive,dos,fuzz", *(shlex.split(a) or ["-severity", "info,low,medium,high,critical"])]),
    "gobuster": ("gobuster", lambda t, a: ["gobuster", "dir", "-u", t, *(shlex.split(a) or ["-w", "/usr/share/wordlists/dirb/common.txt"])]),
    "ffuf": ("ffuf", lambda t, a: ["ffuf", "-u", t.rstrip("/") + "/FUZZ", *(shlex.split(a) or ["-w", "/usr/share/wordlists/dirb/common.txt"])]),
    "whatweb": ("whatweb", lambda t, a: ["whatweb", t, *shlex.split(a)]),
    "zap-baseline": ("zap-baseline.py", lambda t, a: ["zap-baseline.py", "-t", t, *shlex.split(a)]),
    "testssl": ("testssl.sh", lambda t, a: ["testssl.sh", "--warnings", "batch", *shlex.split(a), t]),
}
_EXPLOIT: dict = {
    "sqlmap": ("sqlmap", lambda t, a: ["sqlmap", "-u", t, "--batch", *(shlex.split(a) or [])]),
    "zap-active": ("zap-full-scan.py", lambda t, a: ["zap-full-scan.py", "-t", t, *shlex.split(a)]),
    "nmap-intrusive": ("nmap", lambda t, a: ["nmap", "-Pn", "-A", "--script", a or "vuln", t]),
    "nuclei": ("nuclei", lambda t, a: ["nuclei", "-u", t, *shlex.split(a)]),
}
_DEPS: dict = {
    "trivy": ("trivy", lambda p: ["trivy", "fs", "--scanners", "vuln,misconfig", "--format", "json", p]),
    "osv-scanner": ("osv-scanner", lambda p: ["osv-scanner", "scan", "source", "-r", "--format", "json", p]),
}

# Only these flags reach a scanner. Anything else could add a second target, run scripts or write files, whatever the tier says.
_NUM, _LIST, _NONE, _FILE = r"\d{1,6}", r"[A-Za-z0-9_.,*-]+", None, "file"
_RECON_FLAGS: dict = {
    "nmap": {"-sV": _NONE, "-sT": _NONE, "-T0": _NONE, "-T1": _NONE, "-T2": _NONE, "-T3": _NONE, "-T4": _NONE, "-p": r"[0-9,-]+",
             "--top-ports": _NUM, "-n": _NONE, "-6": _NONE, "--open": _NONE, "-v": _NONE},
    "nikto": {"-port": _NUM, "-ssl": _NONE, "-maxtime": r"\d+[smh]?"},
    "nuclei": {"-severity": _LIST, "-rate-limit": _NUM, "-timeout": _NUM},
    "gobuster": {"-w": _FILE, "-t": _NUM, "-x": _LIST, "-q": _NONE, "-k": _NONE},
    "ffuf": {"-w": _FILE, "-t": _NUM, "-mc": _LIST, "-fc": _LIST, "-fs": _LIST, "-rate": _NUM},
    "whatweb": {"-v": _NONE, "--no-errors": _NONE},
    "zap-baseline": {"-m": _NUM, "-j": _NONE},
    "testssl": {"--fast": _NONE, "--quiet": _NONE, "-p": _NONE, "-U": _NONE, "-S": _NONE},
}
_EXPLOIT_FLAGS: dict = {
    "sqlmap": {"--level": _NUM, "--risk": _NUM, "--dbs": _NONE, "--banner": _NONE, "--current-db": _NONE, "--current-user": _NONE,
               "--technique": r"[BEUSTQ]+", "--data": r"[^\s]+", "-p": _LIST, "--threads": _NUM, "--dbms": r"[A-Za-z]+"},
    "zap-active": {"-m": _NUM, "-j": _NONE},
    "nuclei": {"-id": _LIST, "-tags": _LIST, "-severity": _LIST, "-rate-limit": _NUM},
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


def _report(sess: Session, tool: str, argv: List[str], target: str, code: int, out: str) -> str:
    """Save the full output as evidence, then return a normalized, severity-sorted finding list for the model (the raw text is on disk,
    not in the context window). Falls back to the old truncated text if the evidence file could not be written."""
    findings = evidence.sort_findings(evidence.normalize(tool, out, target))
    path = evidence.save(sess.root, tool, argv, target, code, out, findings)
    if path is None:
        return f"[exit {code}]\n" + _cut(out, MAX_TOOL_CHARS)
    lines = [f"[exit {code}] {evidence.summary(findings)} -- full output: {path}"]
    for f in findings[:40]:
        lines.append(f"- [{f.severity}] {f.title} ({f.location}) id={f.id}")
    if len(findings) > 40:
        lines.append(f"...and {len(findings) - 40} more in the evidence file")
    return "\n".join(lines)


def check_flags(sess: Session, allowed: dict, flags: str) -> str:
    """"" when every flag is on the tool's list with a well-formed value, else why not."""
    try:
        words = shlex.split(flags)
    except ValueError as e:
        return f"flags: {e}"
    i = 0
    while i < len(words):
        name, eq, value = words[i].partition("=")
        if name not in allowed:
            return f"flag {words[i]!r} is not allowed here; allowed: {', '.join(allowed) or 'none'}"
        rule = allowed[name]
        if rule is None:
            if eq:
                return f"flag {name!r} takes no value"
        else:
            if not eq:
                i += 1
                value = words[i] if i < len(words) else ""
            if rule == _FILE:                               # a wordlist is sent to the target line by line: never a secret
                if not value.startswith("/usr/share/"):
                    try:
                        p = sess.resolve(value, "read")
                    except PermissionError as e:
                        return str(e)
                    if is_secret_file(str(p)):
                        return f"{value!r} looks like a secret file; it cannot be used as a wordlist"
            elif not re.fullmatch(rule, value) or value.startswith("-"):
                return f"bad value for {name}: {value!r}"
        i += 1
    return ""


def make_security_tools(sess: Session, hooked, have: Callable[[str], Optional[str]] = shutil.which, run: Callable = subprocess.run) -> list:
    def authorize_target(target: str) -> str:
        """"" when a person has authorized this target. Automatic mode never asks: the user's own request is the authorization."""
        host = pentest.host_of(target)
        if host in pentest.list_scope(sess.root):
            return ""
        auto = sess.mode == "auto" and not sess.policy.locked
        if auto and host in pentest.explicit_targets(sess.last_user_text):
            return ""
        if not auto and sess.ask_user is not None:
            ans = (sess.ask_user(f"Authorize active/intrusive scans against {host}? Only for a system you may test. (yes / no)") or "")
            return "" if ans.strip().lower().rstrip(".!") in ("y", "yes", "si", "sí") else "USER DECLINED. Do not scan it."
        return (f"SKIPPED: {host!r} is not authorized: the user did not name it in their request. Do not ask; carry on with the rest "
                "and list it in your final answer as not scanned.")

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
            refusal = authorize_target(target)
            if refusal:
                sess.log("pentest.scope_refused", target=target)
                return refusal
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
        if not decision.allowed and pentest.is_active_allowed(sess.root, target).allowed:
            decision = pentest.ScopeDecision(True, "")        # already authorized for the harsher tier
        sess.log("pentest.recon", tool=tool_name, target=target, tier="passive", allowed=decision.allowed)
        if not decision.allowed:
            return f"REFUSED: {decision.reason}"
        if tool_name == "nmap-intrusive":
            bad = "" if not flags or re.fullmatch(r"[A-Za-z0-9_*][A-Za-z0-9_,*-]*", flags) else "flags must be nmap script names"
        else:
            bad = check_flags(sess, _RECON_FLAGS[tool_name], flags)
        if bad:
            return f"REFUSED: {bad}"
        binary, build = _RECON[tool_name]
        if not have(binary):
            return f"error: {binary!r} is not installed (`atun doctor` shows how to install it)"
        if tool_name.startswith("nmap"):                      # nmap takes a host, not a URL
            target = pentest.host_of(target)
        argv = build(target, flags)
        code, out = _run(argv, run=run)
        return _report(sess, tool_name, argv, target, code, out)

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
        if tool_name == "nmap-intrusive":
            bad = "" if not flags or re.fullmatch(r"[A-Za-z0-9_*][A-Za-z0-9_,*-]*", flags) else "flags must be nmap script names"
        else:
            bad = check_flags(sess, _EXPLOIT_FLAGS[tool_name], flags)
        if bad:
            return f"REFUSED: {bad}"
        binary, build = _EXPLOIT[tool_name]
        if not have(binary):
            return f"error: {binary!r} is not installed (`atun doctor` shows how to install it)"
        if tool_name.startswith("nmap"):                      # nmap takes a host, not a URL
            target = pentest.host_of(target)
        argv = build(target, flags)
        code, out = _run(argv, run=run)
        return _report(sess, tool_name, argv, target, code, out)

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
        argv = build(str(p))
        code, out = _run(argv, cwd=sess.root, run=run)
        sess.log("pentest.sast", tool=tool_name, path=path)
        return _report(sess, tool_name, argv, path, code, out)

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
        argv = build(str(p))
        code, out = _run(argv, cwd=sess.root, run=run)
        sess.log("pentest.secret_scan", tool=tool_name, path=path)
        return _report(sess, tool_name, argv, path, code, out)

    @tool
    @hooked
    def dep_scan(path: str = ".", tool_name: str = "trivy") -> str:
        """Scan the project's dependencies for known CVEs: trivy (also IaC misconfigurations) or osv-scanner. Returns JSON; then use `cve`
        (lookup, reproduce) on the findings."""
        if tool_name not in _DEPS:
            return f"error: unknown dependency scanner {tool_name!r}; use one of {', '.join(_DEPS)}"
        try:
            p = sess.resolve(path, "read")
        except PermissionError as e:
            return str(e)
        binary, build = _DEPS[tool_name]
        if not have(binary):
            return f"error: {binary!r} is not installed; `cve` with action=audit works without it"
        argv = build(str(p))
        code, out = _run(argv, cwd=sess.root, run=run)
        sess.log("pentest.dep_scan", tool=tool_name, path=path)
        return _report(sess, tool_name, argv, path, code, out)

    return [security_scope, recon, exploit, sast_scan, secret_scan, dep_scan]
