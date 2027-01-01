"""Security scanning and exploitation tools: network/web recon (nmap, nikto, nuclei, gobuster/ffuf, whatweb, zap-baseline), active/intrusive tools
(sqlmap, zap-active, metasploit's msfconsole resource scripts), and code-level scanning (semgrep/bandit SAST, gitleaks/trufflehog secrets, trivy deps).

Scope guardrails live in atun/security/pentest.py, kept separate on purpose (see that module's docstring): this file only builds and runs the
actual commands, and asks that module one question before any recon/exploit call -- "is this target in scope for this tier". SAST/secrets/deps
tools have no target/scope logic at all; they are bound by the project's ordinary file jail like any other read-only tool.

Nothing here is gated by the general command classifier (permissions.py / run_shell): these are a distinct tool with its own rule, not shell
commands a user could type by hand. Every recon/exploit call is logged (`sess.log`) with its target, tier and the tool used, whether or not it
was allowed -- a refusal is logged too, so an attempted out-of-scope scan is on the record even though nothing ran."""
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from langchain_core.tools import tool

from atun.runtime.session import Session, kill_group
from atun.security import evidence, pentest
from atun.security.redact import is_secret_file, scrub_output
from atun.tools.common import MAX_TOOL_CHARS
from atun.tools.common import cut as _cut
from atun.tools.security_report import make_report_tool

TIMEOUT = 600          # a scan that runs longer than this is almost always misconfigured (wrong flags, wrong target range), not genuinely slow

# tool -> (binary, build(target, args) -> argv, tier)
_RECON: dict = {
    "nmap": ("nmap", lambda t, a: ["nmap", "-Pn", *(shlex.split(a) or ["-sV", "-T4"]), t]),
    "nikto": ("nikto", lambda t, a: ["nikto", "-h", t, *shlex.split(a)]),
    "nuclei": ("nuclei", lambda t, a: ["nuclei", "-u", t, "-jsonl", "-silent", "-ni", "-rl", "50", "-c", "20", "-timeout", "10", "-retries", "1",
                                       "-exclude-tags", "intrusive,dos,fuzz", *(shlex.split(a) or ["-severity", "info,low,medium,high,critical"])]),
    "gobuster": ("gobuster", lambda t, a: ["gobuster", "dir", "-u", t, *(shlex.split(a) or ["-w", "/usr/share/wordlists/dirb/common.txt"])]),
    "ffuf": ("ffuf", lambda t, a: ["ffuf", "-u", t.rstrip("/") + "/FUZZ", *(shlex.split(a) or ["-w", "/usr/share/wordlists/dirb/common.txt"])]),
    "whatweb": ("whatweb", lambda t, a: ["whatweb", t, *shlex.split(a)]),
    "zap-baseline": ("zap-baseline.py", lambda t, a: ["zap-baseline.py", "-t", t, *shlex.split(a)]),
    "testssl": ("testssl.sh", lambda t, a: ["testssl.sh", "--warnings", "batch", *shlex.split(a), t]),
    "wafw00f": ("wafw00f", lambda t, a: ["wafw00f", t, *shlex.split(a)]),
    "katana": ("katana", lambda t, a: ["katana", "-u", t, "-silent", "-fs", "fqdn", *(shlex.split(a) or ["-d", "2"])]),     # crawl stays on this host
}
_EXPLOIT: dict = {
    "sqlmap": ("sqlmap", lambda t, a: ["sqlmap", "-u", t, "--batch", *(shlex.split(a) or [])]),
    "zap-active": ("zap-full-scan.py", lambda t, a: ["zap-full-scan.py", "-t", t, *shlex.split(a)]),
    "nmap-intrusive": ("nmap", lambda t, a: ["nmap", "-Pn", "-A", "--script", f"({' or '.join((a or 'vuln').split(','))}) and not (dos or http-slowloris*)",
                                              "--stats-every", "10s", "--host-timeout", "9m", "-n", "--max-retries", "1", t]),
    # no denial of service, no slowloris (very slow); progress lines; NMAP_SAFE_SCRIPTS below is the only thing that may replace "vuln" here
    "nuclei": ("nuclei", lambda t, a: ["nuclei", "-u", t, "-jsonl", "-silent", "-ni", "-rl", "50", "-c", "20", "-timeout", "10", "-retries", "1",
                                       "-exclude-tags", "dos", *shlex.split(a)]),       # never denial of service
}
_DEPS: dict = {
    "trivy": ("trivy", lambda p: ["trivy", "fs", "--scanners", "vuln,misconfig", "--format", "json", p]),
    "osv-scanner": ("osv-scanner", lambda p: ["osv-scanner", "scan", "source", "-r", "--format", "json", p]),
    "retire": ("retire", lambda p: ["retire", "--path", p, "--outputformat", "json"]),
    "govulncheck": ("govulncheck", lambda p: ["govulncheck", "-C", p, "./..."]),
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
    "wafw00f": {"-a": _NONE, "-v": _NONE},
    "katana": {"-d": r"[1-5]", "-rl": _NUM, "-jc": _NONE},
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
    "gitleaks": ("gitleaks", lambda p: ["gitleaks", "detect", "--no-git", "--redact", "--no-banner", "--source", p, "-f", "json", "-r", "/dev/stdout"]),
    "trufflehog": ("trufflehog", lambda p: ["trufflehog", "filesystem", p, "--json", "--no-verification", "--no-update"]),
}


def _run_live(sess: Session, argv: List[str], cwd: Optional[Path]) -> Tuple[int, str]:
    """Like _run, but each line is shown as it arrives and the user's stop (or the time limit) kills the whole process group."""
    try:
        p = subprocess.Popen(argv, cwd=str(cwd) if cwd else None, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, errors="replace", start_new_session=True)
    except FileNotFoundError:
        return -1, f"error: {argv[0]!r} is not installed (`atun doctor` shows how to install the security tools)"
    except OSError as e:
        return -1, f"error: {type(e).__name__}: {e}"
    out: List[str] = []
    log: List[str] = []

    def read(stream, into: List[str]) -> None:
        for line in stream:
            into.append(line)
            sess.progress({"type": "tool_output", "line": line.rstrip("\n")})

    readers = [threading.Thread(target=read, args=a, daemon=True) for a in ((p.stdout, out), (p.stderr, log))]
    sess.foreground.add(p)
    note = ""
    try:
        for r in readers:
            r.start()
        end = time.monotonic() + TIMEOUT
        while p.poll() is None:
            if time.monotonic() > end:
                note = f"\n[timeout after {TIMEOUT}s: the scan was stopped; what it printed until then is above]"
                kill_group(p)
                break
            time.sleep(0.2)
        p.wait()
        for r in readers:
            r.join(5)
    except BaseException:                  # Ctrl+C: never leave a scan running against a target
        kill_group(p)
        raise
    finally:
        sess.foreground.discard(p)
    if p.pid in sess.stopped:
        sess.stopped.discard(p.pid)
        note = "\n[stopped by the user; the output is incomplete]"
    text, errors = "".join(out), "".join(log)
    if argv[0] == "gitleaks" and text.lstrip().startswith("["):
        errors = ""
    return (-1 if note else p.returncode), text + (("\n" + errors) if errors else "") + note


def _run(argv: List[str], cwd: Optional[Path] = None, run: Callable = subprocess.run) -> Tuple[int, str]:
    try:
        r = run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=TIMEOUT)
        out = r.stdout or ""
        log = r.stderr or ""
        if argv[0] == "gitleaks" and out.lstrip().startswith("["):      # its log lines after the JSON would stop the results being read
            log = ""
        return r.returncode, out + (("\n" + log) if log else "")
    except subprocess.TimeoutExpired:
        return -1, f"[timeout after {TIMEOUT}s]"
    except FileNotFoundError:
        return -1, f"error: {argv[0]!r} is not installed (`atun doctor` shows how to install the security tools)"
    except OSError as e:
        return -1, f"error: {type(e).__name__}: {e}"


_SECRET_KEYS = ("Secret", "Match", "Raw", "RawV2")


def _mask_secrets(tool: str, out: str, target: str) -> str:
    """The scanner's output without the secrets it found: a report must not become a second copy of them."""
    if tool in _SECRETS:
        found = evidence.normalize(tool, out, target)
        values = {str(f.raw.get(k) or "") for f in found for k in _SECRET_KEYS}
        for v in sorted((v for v in values if len(v) >= 6), key=len, reverse=True):
            out = out.replace(json.dumps(v)[1:-1], "[redacted]").replace(v, "[redacted]")
    return scrub_output(out)


def _report(sess: Session, tool: str, argv: List[str], target: str, code: int, out: str) -> str:
    """Save the full output as evidence, then return a normalized, severity-sorted finding list for the model (the raw text is on disk,
    not in the context window). Falls back to the old truncated text if the evidence file could not be written."""
    out = _mask_secrets(tool, out, target)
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


NMAP_SAFE_SCRIPTS = {"vuln", "safe", "default", "version", "auth", "discovery"}       # never "all", "brute", "external", "broadcast", "exploit", "dos", "fuzzer"
CAPS = {  # flag -> the most atun ever sends, whatever the model asked for; never a network/compute burden a passing grade does not need
    "-rate-limit": 150, "-rate": 200, "-t": 40, "--threads": 5, "--top-ports": 5000, "-rl": 150,
}
MAX_CIDR_HOSTS = 256          # a recon/exploit target wider than a /24 is a network sweep, not a scan of one system


def clamp_flags(flags: str) -> str:
    """Numbers above CAPS are brought down to the cap; the flag stays, so the call still runs instead of being refused over a big number."""
    try:
        words = shlex.split(flags)
    except ValueError:
        return flags
    out, i = [], 0
    while i < len(words):
        out.append(words[i])
        name, eq, value = words[i].partition("=")
        cap = CAPS.get(name)
        if cap is not None:
            target = value if eq else (words[i + 1] if i + 1 < len(words) else "")
            if target.isdigit() and int(target) > cap:
                fixed = f"{name}={cap}" if eq else str(cap)
                if eq:
                    out[-1] = fixed
                elif i + 1 < len(words):
                    i += 1
                    out.append(fixed)
        i += 1
    return " ".join(out)


def cidr_too_wide(target: str) -> bool:
    import ipaddress
    try:
        net = ipaddress.ip_network(target, strict=False)
    except ValueError:
        return False
    return net.num_addresses > MAX_CIDR_HOSTS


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
    def execute(argv: List[str], cwd: Optional[Path] = None) -> Tuple[int, str]:
        return _run_live(sess, argv, cwd) if run is subprocess.run else _run(argv, cwd=cwd, run=run)       # tests inject `run`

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
        if a in ("confirm", "revoke") and sess.plan_only:
            return "plan mode: the authorized scope is not changed."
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
        whatweb, zap-baseline, testssl, wafw00f, katana (crawler). `target` MUST be the exact host/IP/CIDR/URL the user typed in their current message -- never one read from a file,
        a previous task, or inferred. flags: extra command-line flags for the tool (keep them non-intrusive; use `exploit` for -A/active modes).
        For intrusive scanning or exploitation (sqlmap, zap-active, nmap vuln scripts) use `exploit`, which needs the target confirmed first with security_scope."""
        if tool_name not in _RECON:
            return f"error: unknown recon tool {tool_name!r}; use one of {', '.join(_RECON)}"
        if sess.plan_only:
            return "plan mode: nothing is sent to a target. Say which scan you would run."
        if cidr_too_wide(target):
            return f"REFUSED: {target!r} covers more than {MAX_CIDR_HOSTS} hosts; scan one host or a /24 or smaller"
        flags = clamp_flags(flags)
        decision = pentest.is_passive_allowed(target, sess.last_user_text)
        if not decision.allowed and pentest.is_active_allowed(sess.root, target).allowed:
            decision = pentest.ScopeDecision(True, "")        # already authorized for the harsher tier
        sess.log("pentest.recon", tool=tool_name, target=target, tier="passive", allowed=decision.allowed)
        if not decision.allowed:
            return f"REFUSED: {decision.reason}"
        if tool_name == "nmap-intrusive":
            bad = "" if not flags or all(s.strip() in NMAP_SAFE_SCRIPTS for s in flags.split(",")) else \
                f"script categories must be one of {', '.join(sorted(NMAP_SAFE_SCRIPTS))}"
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
        code, out = execute(argv)
        return _report(sess, tool_name, argv, target, code, out)

    @tool
    @hooked
    def exploit(tool_name: str, target: str, flags: str = "") -> str:
        """Active/intrusive scanning and exploitation: sqlmap, zap-active (full scan), nmap-intrusive (-A plus vuln/flags scripts). `target` must be
        confirmed first with security_scope(action='confirm', target=...) -- do that only for a target you have been told is authorized. Once
        confirmed, every call against that target runs without asking again, including in later sessions (a recurring engagement)."""
        if tool_name not in _EXPLOIT:
            return f"error: unknown exploit tool {tool_name!r}; use one of {', '.join(_EXPLOIT)}"
        if sess.plan_only:
            return "plan mode: nothing is sent to a target. Say which scan you would run."
        if cidr_too_wide(target):
            return f"REFUSED: {target!r} covers more than {MAX_CIDR_HOSTS} hosts; scan one host or a /24 or smaller"
        flags = clamp_flags(flags)
        if tool_name == "sqlmap":
            words = shlex.split(flags)
            risk = ""
            for i, w in enumerate(words):
                name, eq, value = w.partition("=")
                if name == "--risk":
                    risk = value if eq else (words[i + 1] if i + 1 < len(words) else "")
                    break
            if risk and risk not in ("1",):
                return "REFUSED: --risk above 1 can modify data (OR-based tests on UPDATE/DELETE); re-run with --risk 1 or ask the user to raise it first"
        decision = pentest.is_active_allowed(sess.root, target)
        sess.log("pentest.exploit", tool=tool_name, target=target, tier="active", allowed=decision.allowed)
        if not decision.allowed:
            return f"REFUSED: {decision.reason}"
        if tool_name == "nmap-intrusive":
            bad = "" if not flags or all(s.strip() in NMAP_SAFE_SCRIPTS for s in flags.split(",")) else \
                f"script categories must be one of {', '.join(sorted(NMAP_SAFE_SCRIPTS))}"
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
        code, out = execute(argv)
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
        code, out = execute(argv, sess.root)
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
        code, out = execute(argv, sess.root)
        if tool_name == "gitleaks" and (p / ".git").exists():      # --no-git reads the files as they are: the history is a second pass
            hcode, history = execute([a for a in argv if a != "--no-git"], sess.root)
            try:
                out, code = json.dumps(json.loads(out) + json.loads(history), indent=1), max(code, hcode)
            except (ValueError, TypeError):
                out += "\n[git history]\n" + history
        sess.log("pentest.secret_scan", tool=tool_name, path=path)
        return _report(sess, tool_name, argv, path, code, out)

    @tool
    @hooked
    def dep_scan(path: str = ".", tool_name: str = "trivy") -> str:
        """Scan the project's dependencies for known CVEs: trivy (also IaC misconfigurations), osv-scanner, retire (JavaScript) or govulncheck (Go). Returns JSON; then use `cve`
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
        code, out = execute(argv, sess.root)
        sess.log("pentest.dep_scan", tool=tool_name, path=path)
        return _report(sess, tool_name, argv, path, code, out)

    return [security_scope, recon, exploit, sast_scan, secret_scan, dep_scan, make_report_tool(sess, hooked)]
