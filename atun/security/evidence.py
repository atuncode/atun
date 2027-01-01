"""Evidence store and finding normalizer for the security-scanning tools (atun/tools/security_scan.py).

Two jobs, both about making a scan result usable as a deliverable instead of a wall of truncated text:

  save()      every scan's FULL raw output is written to $ATUN_STATE_DIR/pentest/<engagement>/<ts>-<tool>.json, so nothing is lost to
              MAX_TOOL_CHARS and a finding can be re-read, diffed against a later run, or handed to a client.
  normalize() each tool's own output shape (nuclei JSONL, semgrep JSON, bandit JSON, gitleaks JSON, trivy JSON, osv-scanner JSON,
              nmap/nikto/whatweb/ffuf/gobuster/testssl text) is mapped onto ONE finding record, so severity and triage mean the same thing
              whichever scanner produced the line.

The engagement is the project directory name plus a short hash of its real path: two checkouts of the same repo do not share evidence, and
the directory name stays readable in a report. Nothing here decides whether a scan may run -- that is atun/security/pentest.py.
"""
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from atun.config import state_dir

SEVERITIES = ("critical", "high", "medium", "low", "info")
_RANK = {s: i for i, s in enumerate(SEVERITIES)}

# every scanner spells severity differently; fold them onto the five levels above
_SEV_WORDS = {
    "critical": "critical", "crit": "critical", "blocker": "critical",
    "high": "high", "error": "high", "severe": "high",
    "medium": "medium", "moderate": "medium", "warning": "medium", "warn": "medium", "med": "medium",
    "low": "low", "minor": "low", "note": "low",
    "info": "info", "informational": "info", "information": "info", "unknown": "info", "": "info",
}


def severity_of(raw: Any) -> str:
    """Any scanner's severity word/number -> one of SEVERITIES. Unknown or missing -> 'info' (never silently 'high')."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        # CVSS-style score
        return "critical" if raw >= 9 else "high" if raw >= 7 else "medium" if raw >= 4 else "low" if raw > 0 else "info"
    return _SEV_WORDS.get(str(raw or "").strip().lower(), "info")


def score_severity(raw: Any) -> Optional[str]:
    """A plain numeric CVSS score -> a severity word. None for anything else, a CVSS VECTOR string ("CVSS:3.1/AV:N/...") among them:
    the vector has no score written in it (computing one needs the real CVSS base-score formula, not a guess), so the caller keeps
    whatever severity word it already had instead of silently downgrading it to 'info'."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return severity_of(raw)
    try:
        return severity_of(float(str(raw or "").strip()))
    except ValueError:
        return None


@dataclass
class Finding:
    """One normalized finding. `id` is stable across runs (tool + rule + location), so a re-scan can be diffed against an earlier one."""
    id: str
    tool: str
    severity: str
    title: str
    target: str = ""
    location: str = ""
    evidence: str = ""
    reference: str = ""
    raw: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


def _fid(tool: str, rule: str, location: str) -> str:
    h = hashlib.sha1(f"{tool}|{rule}|{location}".encode("utf-8", "replace")).hexdigest()[:10]
    return f"{tool}-{h}"


def _clip(s: Any, n: int = 400) -> str:
    t = " ".join(str(s or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


# ------------------------------------------------------------------ per-tool normalizers
def _json_lines(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _whole_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None


def _nuclei(text: str, target: str) -> list[Finding]:
    out = []
    for d in _json_lines(text):
        info = d.get("info") or {}
        loc = str(d.get("matched-at") or d.get("host") or target)
        rule = str(d.get("template-id") or info.get("name") or "nuclei")
        out.append(Finding(
            id=_fid("nuclei", rule, loc), tool="nuclei", severity=severity_of(info.get("severity")),
            title=_clip(info.get("name") or rule, 160), target=target, location=loc,
            evidence=_clip(d.get("extracted-results") or d.get("matcher-name") or d.get("curl-command") or ""),
            reference=_clip((info.get("reference") or [""])[0] if isinstance(info.get("reference"), list) else info.get("reference") or ""),
            raw=d))
    return out


def _first_ref(refs: Any) -> str:
    """semgrep's metadata.references is a list of URLs (or a single string): keep the first one."""
    if isinstance(refs, list):
        return str(refs[0]) if refs else ""
    return str(refs or "")


def _semgrep(text: str, target: str) -> list[Finding]:
    doc = _whole_json(text) or {}
    out = []
    for r in doc.get("results") or []:
        extra = r.get("extra") or {}
        rule = str(r.get("check_id") or "semgrep")
        loc = f"{r.get('path', '')}:{(r.get('start') or {}).get('line', '')}"
        out.append(Finding(
            id=_fid("semgrep", rule, loc), tool="semgrep", severity=severity_of(extra.get("severity")),
            title=_clip(extra.get("message") or rule, 160), target=target, location=loc,
            evidence=_clip((extra.get("lines") or "").strip()),
            reference=_clip(_first_ref((extra.get("metadata") or {}).get("references"))),
            raw=r))
    return out


def _bandit(text: str, target: str) -> list[Finding]:
    doc = _whole_json(text) or {}
    out = []
    for r in doc.get("results") or []:
        rule = str(r.get("test_id") or r.get("test_name") or "bandit")
        loc = f"{r.get('filename', '')}:{r.get('line_number', '')}"
        out.append(Finding(
            id=_fid("bandit", rule, loc), tool="bandit", severity=severity_of(r.get("issue_severity")),
            title=_clip(f"{rule} {r.get('test_name') or ''}".strip(), 160), target=target, location=loc,
            evidence=_clip(r.get("issue_text") or r.get("code") or ""), reference=_clip(r.get("more_info") or ""), raw=r))
    return out


def _gitleaks(text: str, target: str) -> list[Finding]:
    doc = _whole_json(text)
    rows = doc if isinstance(doc, list) else (doc or {}).get("findings") or _json_lines(text)
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        rule = str(r.get("RuleID") or r.get("rule_id") or "gitleaks")
        loc = f"{r.get('File') or r.get('file') or ''}:{r.get('StartLine') or r.get('start_line') or ''}"
        out.append(Finding(
            id=_fid("gitleaks", rule, loc), tool="gitleaks", severity="high",
            title=_clip(r.get("Description") or rule, 160), target=target, location=loc,
            evidence=_clip(r.get("Description") or rule), reference=_clip(r.get("Link") or ""), raw=r))
    return out


def _trufflehog(text: str, target: str) -> list[Finding]:
    out = []
    for r in _json_lines(text):
        rule = str(r.get("DetectorName") or "trufflehog")
        loc = str((r.get("SourceMetadata") or {}).get("Data", {}).get("Filesystem", {}).get("file") or target)
        out.append(Finding(
            id=_fid("trufflehog", rule, loc), tool="trufflehog", severity="high",
            title=_clip(f"{rule} credential", 160), target=target, location=loc,
            evidence=_clip(r.get("Raw") or r.get("Redacted") or ""), reference=_clip(r.get("SourceName") or ""), raw=r))
    return out


def _trivy(text: str, target: str) -> list[Finding]:
    doc = _whole_json(text) or {}
    out = []
    for res in doc.get("Results") or []:
        loc0 = str(res.get("Target") or target)
        for v in res.get("Vulnerabilities") or []:
            rule = str(v.get("VulnerabilityID") or "trivy")
            out.append(Finding(
                id=_fid("trivy", rule, f"{loc0}:{v.get('PkgName', '')}"), tool="trivy",
                severity=severity_of(v.get("Severity")), title=_clip(f"{rule} {v.get('Title') or ''}".strip(), 160), target=target,
                location=f"{loc0}:{v.get('PkgName', '')}@{v.get('InstalledVersion', '')}",
                evidence=_clip(f"{v.get('PkgName', '')} {v.get('InstalledVersion', '')} -> {v.get('FixedVersion') or 'no fix'}"),
                reference=_clip(v.get("PrimaryURL") or ""), raw=v))
        for m in res.get("Misconfigurations") or []:
            rule = str(m.get("ID") or "trivy-misconfig")
            out.append(Finding(
                id=_fid("trivy", rule, loc0), tool="trivy", severity=severity_of(m.get("Severity")),
                title=_clip(m.get("Title") or rule, 160), target=target, location=loc0,
                evidence=_clip(m.get("Message") or ""), reference=_clip(m.get("PrimaryURL") or ""), raw=m))
    return out


def _osv(text: str, target: str) -> list[Finding]:
    doc = _whole_json(text) or {}
    out = []
    for res in doc.get("results") or []:
        for p in res.get("packages") or []:
            pkg = (p.get("package") or {}).get("name", "")
            for v in p.get("vulnerabilities") or []:
                rule = str(v.get("id") or "osv")
                sev = severity_of((v.get("database_specific") or {}).get("severity"))
                for s in v.get("severity") or []:
                    sev = score_severity(s.get("score")) or sev
                    break
                out.append(Finding(
                    id=_fid("osv-scanner", rule, pkg), tool="osv-scanner", severity=sev,
                    title=_clip(f"{rule} {v.get('summary') or ''}".strip(), 160), target=target, location=pkg,
                    evidence=_clip(v.get("details") or ""), reference=_clip(v.get("id") or ""), raw=v))
    return out


_NMAP_LINE = re.compile(r"^(\d{1,5})/(tcp|udp)\s+open\s+(\S+)?\s*(.*)$")
_NIKTO_LINE = re.compile(r"^\+\s+(.*)$")
_FFUF_LINE = re.compile(r"^(/\S*)\s+\[Status:\s*(\d+)")


def _nmap(text: str, target: str) -> list[Finding]:
    out = []
    for line in text.splitlines():
        m = _NMAP_LINE.match(line.strip())
        if m:
            port, proto, svc, ver = m.groups()
            loc = f"{target}:{port}/{proto}"
            out.append(Finding(
                id=_fid("nmap", f"{port}/{proto}", loc), tool="nmap", severity="low",
                title=_clip(f"open port {port}/{proto} {svc or ''}".strip(), 160), target=target, location=loc,
                evidence=_clip(ver), raw={"line": line.strip()}))
    return out


def _nikto(text: str, target: str) -> list[Finding]:
    out = []
    for line in text.splitlines():
        m = _NIKTO_LINE.match(line.strip())
        if m and not m.group(1).lower().startswith(("target ", "server:", "start time", "end time")):
            body = m.group(1)
            sev = "medium" if re.search(r"\b(vulnerab|inject|xss|traversal|disclos|outdated)\w*", body, re.I) else "info"
            out.append(Finding(
                id=_fid("nikto", body[:80], target), tool="nikto", severity=sev, title=_clip(body, 160),
                target=target, location=target, evidence=_clip(body), raw={"line": line.strip()}))
    return out


def _ffuf(text: str, target: str) -> list[Finding]:
    out = []
    for line in text.splitlines():
        m = _FFUF_LINE.match(line.strip())
        if m:
            path, status = m.groups()
            loc = target.rstrip("/") + path
            out.append(Finding(
                id=_fid("ffuf", path, loc), tool="ffuf", severity="info" if status in ("404", "403") else "low",
                title=_clip(f"{status} {path}", 160), target=target, location=loc, evidence=_clip(line.strip()),
                raw={"line": line.strip()}))
    return out


def _generic(tool: str, text: str, target: str) -> list[Finding]:
    """A tool with no parser yet: keep the output as one info finding so it is still in the report and the evidence file."""
    return [Finding(id=_fid(tool, "output", target), tool=tool, severity="info",
                    title=_clip(f"{tool} output", 160), target=target, location=target,
                    evidence=_clip(text, 400), raw={})]


_PARSERS = {
    "nuclei": _nuclei, "semgrep": _semgrep, "bandit": _bandit, "gitleaks": _gitleaks, "trufflehog": _trufflehog,
    "trivy": _trivy, "osv-scanner": _osv, "nmap": _nmap, "nmap-intrusive": _nmap, "nikto": _nikto, "ffuf": _ffuf,
}


def normalize(tool: str, text: str, target: str = "") -> list[Finding]:
    """Map one scanner's raw output onto Finding records. Never raises: an unparseable output becomes one info finding."""
    fn = _PARSERS.get(tool)
    if fn is None:
        return _generic(tool, text, target)
    try:
        found = fn(text, target)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return _generic(tool, text, target)
    return found or _generic(tool, text, target)


def sort_findings(findings: Iterable[Finding]) -> list[Finding]:
    """Most severe first, then by tool and location, so two runs of the same scan list findings in the same order."""
    return sorted(findings, key=lambda f: (_RANK.get(f.severity, 99), f.tool, f.location, f.id))


# ------------------------------------------------------------------ evidence store
def engagement_of(root: Path) -> str:
    """A stable, readable name for this project's engagement: <dir name>-<8 hex of the real path>."""
    real = str(Path(root).resolve())
    return f"{Path(root).name or 'project'}-{hashlib.sha1(real.encode()).hexdigest()[:8]}"


def evidence_dir(root: Path) -> Path:
    return state_dir() / "pentest" / engagement_of(root)


def write_private(path: Path, text: str) -> None:
    """Readable by the owner only: scan output names weaknesses of a real system."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def save(root: Path, tool: str, argv: list[str], target: str, exit_code: int, output: str,
         findings: list[Finding] | None = None) -> Path | None:
    """Write the full raw output plus the normalized findings. Returns the file, or None if it could not be written (never raises:
    losing evidence must not lose the scan result the model is waiting for)."""
    try:
        d = evidence_dir(root)
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", tool)[:40]
        f = d / f"{stamp}-{safe}.json"
        n = 1
        while f.exists():
            n += 1
            f = d / f"{stamp}-{safe}-{n}.json"
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "engagement": engagement_of(root), "tool": tool,
               "target": target, "argv": argv, "exit": exit_code, "output": output,
               "findings": [x.as_dict() for x in (findings or [])]}
        write_private(f, json.dumps(rec, ensure_ascii=False, indent=1))
        return f
    except OSError:
        return None


def load(path: Path) -> dict | None:
    """Read one evidence file back (for a report or a diff against a later run)."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def latest(root: Path, tool: str = "") -> list[Path]:
    """Evidence files for this engagement, newest first, optionally only one tool's."""
    d = evidence_dir(root)
    if not d.is_dir():
        return []
    files = sorted(d.glob("*.json"), key=lambda f: (f.name[:15], f.stat().st_mtime_ns), reverse=True)
    return [f for f in files if not tool or f"-{re.sub(r'[^A-Za-z0-9_.-]', '_', tool)[:40]}" in f.name]


def diff(old: list[Finding], new: list[Finding]) -> dict:
    """What a re-scan changed: findings that appeared, disappeared, or changed severity. Keyed by Finding.id."""
    a = {f.id: f for f in old}
    b = {f.id: f for f in new}
    return {
        "new": [b[i] for i in b if i not in a],
        "fixed": [a[i] for i in a if i not in b],
        "changed": [(a[i], b[i]) for i in b if i in a and a[i].severity != b[i].severity],
    }


def summary(findings: Iterable[Finding]) -> str:
    """One-line severity tally, e.g. '2 critical, 5 high, 11 medium, 3 low, 40 info'."""
    counts = {s: 0 for s in SEVERITIES}
    for f in findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    parts = [f"{counts[s]} {s}" for s in SEVERITIES if counts[s]]
    return ", ".join(parts) if parts else "no findings"
