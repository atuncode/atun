"""What turns scan output into a result someone can act on: compare with the previous run, record what was covered, record a finding with its
evidence, export SARIF, and short playbooks. Everything is written to the engagement's evidence folder (never into the project), nothing here
runs a command or touches a target, and no target named in these records becomes authorized (that is atun/security/pentest.py)."""
import json
import time
from pathlib import Path
from typing import List

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.security import evidence
from atun.security.redact import scrub_output

STATUSES = ("reported", "no_issue_found", "ruled_out", "not_applicable", "follow_up")
# a status that claims something was checked and found clean must say HOW it was checked: "ruled_out" with no evidence is an opinion
NEEDS_EVIDENCE = ("ruled_out", "not_applicable", "follow_up")
PLAYBOOKS = {
    "verify": (
        "Telling a real finding from a false positive.\n"
        "1) Reproduce it with the smallest harmless request or input that still shows it. If you cannot reproduce it, it is not a finding yet.\n"
        "2) Say what an attacker must already have: no access, a normal account, an admin account, or local code execution. That precondition is "
        "half the severity.\n"
        "3) Read the code or configuration that handles the input. A scanner matches a pattern; only the handler tells you whether the pattern is "
        "reachable and whether anything validates it first.\n"
        "4) Rate severity by what you proved, not by the scanner's label. A critical template on an unreachable path is not critical. Write the "
        "rating you can defend from the evidence you actually have.\n"
        "5) If part of the chain is unproven, say which part. 'Reported, with the reach unverified' is honest; a confident wrong severity is not."
    ),
    "dismiss": (
        "Deciding something is NOT a problem.\n"
        "Look for the specific reason it is not: input validated or encoded earlier in the flow; the path is unreachable from any entry point; it "
        "is test, example or dead code; a framework default already protects it; the version is already patched; the scanner matched a string that "
        "is not the vulnerable construct.\n"
        "Write down which of these you checked and what you saw. 'I could not tell' is follow_up, not ruled_out. A dismissal with no evidence is "
        "worse than an open finding, because it closes the question."
    ),
    "fix": (
        "Checking a fix actually closes the gap.\n"
        "1) Re-run the same check that found it, against the fixed code.\n"
        "2) Try one variation the fix might miss: another encoding, another HTTP method, another parameter, the same input through a different "
        "route. A fix that blocks the exact payload is a filter, not a fix.\n"
        "3) Run the project's tests.\n"
        "4) Record what is still unverified. If you only tested one path, say so."
    ),
    "diff": (
        "Reviewing a change for what it newly exposes.\n"
        "Look only at what the diff adds or removes, then follow each new input to where it is used. Check authorization on every new route or "
        "handler, and check secrets, shell, SQL, file paths, URLs and deserialization in the changed lines. A change that adds a parameter is a "
        "change that adds an input; a change that adds a route is a change that adds an entry point."
    ),
    "access_control": (
        "Access-control bugs: one user reaching another's data, or a normal user doing an admin action.\n"
        "1) Find the identifier the request carries (an id, a slug, an email) and ask whether the server checks that the caller owns it, or only "
        "that the caller is logged in. Authentication is not authorization.\n"
        "2) Test horizontally: two accounts at the same level, one reading or changing the other's object. Then vertically: a normal account "
        "calling an admin route.\n"
        "3) Check the check itself: is it on the route, on the object, or only in the UI? A hidden button is not a control.\n"
        "4) Look for the pattern that skips the check: a bulk endpoint, an export, a search that returns other users' rows, an id taken from the "
        "body instead of the session.\n"
        "5) Prove it with two real accounts and the exact request. 'The id is guessable' is a hypothesis until you have fetched someone else's row."
    ),
    "injection": (
        "Injection bugs: SQL and the family around it.\n"
        "1) Find where user input reaches an interpreter: a query, a shell, a template, an LDAP filter, a path. Trace it from the request to that "
        "call.\n"
        "2) Distinguish concatenation from parameterization by reading the code, not by firing a quote. A quote that errors proves the input "
        "reached the query; it does not prove the query is exploitable.\n"
        "3) Prove impact with the smallest payload that shows it: a boolean difference, a time delay, or a read of one row you are allowed to see. "
        "Do not dump a table to prove a point.\n"
        "4) Check the second-order path: input stored now and used in a query later is still injection, and a filter on the way in does not cover "
        "it.\n"
        "5) Note what would have blocked it (a WAF, a cast, an allowlist) and whether that is a control or an accident."
    ),
    "agent_security": (
        "Agent and LLM security, including atun itself.\n"
        "1) Prompt injection through content the agent reads: a file, a web page, a scan result, a tool output. Text in data is not an instruction; "
        "check whether the agent treats it as one.\n"
        "2) Tool-argument smuggling: can content the agent reads steer a tool's arguments (a path, a URL, a target, a flag string) somewhere the "
        "user never asked for?\n"
        "3) Check what the agent can do without asking: which tools run without approval, which paths are writable, which commands are allowed. "
        "The blast radius of a successful injection is exactly that set.\n"
        "4) Secrets in context: what the agent can read that it should not, and what it writes into logs, evidence files or reports.\n"
        "5) For atun specifically: the scope guard (atun/security/pentest.py) authorizes targets, not actions; free-form tool flags are an input "
        "like any other."
    ),
    "business_logic": (
        "Business-logic and race-condition bugs: the ones no scanner finds.\n"
        "1) Read what the feature is supposed to guarantee (one coupon per user, a price that cannot go negative, a state machine that only moves "
        "forward) and find the request that breaks the guarantee while every individual check passes.\n"
        "2) Look for state changed in two steps: check-then-act with a gap is a race. Send the two requests at once and see whether both succeed.\n"
        "3) Look for values the client controls that the server trusts: a price, a quantity, a role, an id, a total.\n"
        "4) Prove it with the sequence of requests and the resulting state, not with a description of the flaw."
    ),
    "mass_assignment": (
        "Mass assignment and hidden-parameter pollution.\n"
        "1) Find the endpoint that binds request fields onto a model or record. Ask which fields the caller is allowed to set and whether the "
        "binding is an allowlist or 'everything that matches a column'.\n"
        "2) Send a field the UI never shows: is_admin, role, owner_id, verified, balance, created_at. A field the form omits is still a field the "
        "binder may accept.\n"
        "3) Check nested objects and arrays too: a nested key often bypasses a top-level allowlist.\n"
        "4) Prove it by reading the record back and showing the field changed."
    ),
}


def _notes(root: Path, name: str) -> Path:
    return evidence.evidence_dir(root) / "notes" / f"{name}.json"


def _entries(root: Path, name: str) -> List[dict]:
    data = evidence.load(_notes(root, name))
    return data if isinstance(data, list) else []


def _add(root: Path, name: str, entry: dict) -> None:
    entry = {k: scrub_output(v) if isinstance(v, str) else v for k, v in entry.items()}
    entry["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    evidence.write_private(_notes(root, name), json.dumps([*_entries(root, name), entry], ensure_ascii=False, indent=1))


def _findings_of(path: Path) -> list:
    return [evidence.Finding(**f) for f in (evidence.load(path) or {}).get("findings", [])]


def _incomplete(run: dict) -> bool:
    """A scan that was stopped, timed out, did not start or gave up on the host: what it did not report was not checked."""
    return run.get("exit") == -1 or "due to host timeout" in str(run.get("output", ""))


def compare(root: Path, tool_name: str) -> str:
    """The newest run of a scanner against the run before it on the same target."""
    runs = [(p, evidence.load(p) or {}) for p in evidence.latest(root, tool_name)]
    runs = [(p, d) for p, d in runs if d.get("tool") == tool_name]
    if not runs:
        return f"no saved run of {tool_name!r} in this project."
    newest, data = runs[0]
    earlier = next((p for p, d in runs[1:] if d.get("target") == data.get("target")), None)
    if earlier is None:
        return f"only one run of {tool_name} on {data.get('target')!r}: nothing to compare with yet."
    d = evidence.diff(_findings_of(earlier), _findings_of(newest))
    lines = [f"{tool_name} on {data.get('target')}: {len(d['new'])} new, {len(d['fixed'])} gone, {len(d['changed'])} changed severity"]
    if _incomplete(data) or _incomplete(evidence.load(earlier) or {}):
        lines.append("WARNING: one of the two runs is INCOMPLETE (stopped, timed out or failed): 'gone' and 'new' cannot be trusted.")
    lines += [f"+ [{f.severity}] {f.title} ({f.location})" for f in d["new"][:20]]
    lines += [f"- [{f.severity}] {f.title} ({f.location})" for f in d["fixed"][:20]]
    lines += [f"~ {a.severity} -> {b.severity} {b.title}" for a, b in d["changed"][:10]]
    lines.append("(a finding whose line number moved shows as one gone and one new; 'gone' is not proof of a fix)")
    return "\n".join(lines)


def sarif(root: Path) -> dict:
    """SARIF 2.1.0 of the newest run of every scanner and target, plus the recorded findings."""
    newest: dict = {}
    for p in evidence.latest(root):
        d = evidence.load(p) or {}
        newest.setdefault((d.get("tool"), d.get("target")), d)
    rows = [f for d in newest.values() for f in d.get("findings", [])] + _entries(root, "findings")
    level = {"critical": "error", "high": "error", "medium": "warning", "low": "note", "info": "note"}
    results = []
    for f in rows:
        uri, _, line = str(f.get("location", "")).rpartition(":")
        if not (uri and line.isdigit()):
            uri, line = str(f.get("location", "")), ""
        where: dict = {"artifactLocation": {"uri": uri or "unknown"}}
        if line and int(line) > 0:
            where["region"] = {"startLine": int(line)}
        results.append({"ruleId": str(f.get("id") or f.get("title") or "finding"), "level": level.get(f.get("severity"), "note"),
                        "message": {"text": str(f.get("title", ""))}, "locations": [{"physicalLocation": where}]})
    return {"version": "2.1.0", "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "runs": [{"tool": {"driver": {"name": "atun"}}, "results": results}]}


def make_report_tool(sess: Session, hooked):
    @tool
    @hooked
    def security_report(action: str, tool_name: str = "", item: str = "", status: str = "", note: str = "", severity: str = "",
                        location: str = "", proof: str = "", counterevidence: str = "") -> str:
        """Security results. action: compare (tool_name: what changed since its previous run) | cover (item, status reported/
        no_issue_found/ruled_out/not_applicable/follow_up, note; ruled_out, not_applicable and follow_up also need evidence: how you
        checked) | coverage (what was scanned and reviewed) | finding (item=title, severity, location, proof, counterevidence=what you
        checked that could have dismissed it; record only what you verified) | findings | sarif (export file) | playbook (item: verify,
        dismiss, fix, diff, access_control, injection, agent_security, business_logic, mass_assignment)."""
        a = action.strip().lower()
        if a == "compare":
            return compare(sess.root, tool_name)
        if a == "playbook":
            return PLAYBOOKS.get(item.strip().lower(), "playbooks: " + ", ".join(PLAYBOOKS))
        if a == "coverage":
            runs = sorted({f"{d.get('tool')} on {d.get('target')}" + (" (INCOMPLETE)" if _incomplete(d) else "")
                           for d in ((evidence.load(p) or {}) for p in evidence.latest(sess.root))})
            rows = [f"- [{e['status']}] {e['item']}: {e.get('note', '')}" + (f" (evidence: {e['evidence']})" if e.get("evidence") else "")
                    + (f" (by {e['by']})" if e.get("by") else "")
                    for e in _entries(sess.root, "coverage")]
            return "\n".join(["scans run: " + (", ".join(runs) or "none"), *(rows or ["nothing recorded as reviewed"]),
                              "anything not listed here was NOT tested."])
        if a == "findings":
            return "\n".join(f"- [{e['severity']}] {e['title']} ({e['location']})" for e in _entries(sess.root, "findings")) or "no recorded findings."
        if sess.plan_only:
            return "plan mode: nothing is recorded. Describe it in your answer instead."
        if a == "cover":
            if status not in STATUSES or not item.strip():
                return "error: cover needs item and status (" + ", ".join(STATUSES) + ")"
            if status in NEEDS_EVIDENCE and not note.strip():
                return (f"error: '{status}' needs a note saying how you checked it (what you looked at, what you saw). "
                        "A dismissal with no evidence is worse than an open finding.")
            _add(sess.root, "coverage", {"item": item, "status": status, "note": note, "by": "agent"})
            return f"recorded: {item} [{status}]"
        if a == "finding":
            given = {"item": item, "location": location, "proof": proof, "counterevidence": counterevidence}
            missing = [k for k, v in given.items() if not v.strip()] + ([] if severity in evidence.SEVERITIES else ["severity"])
            if missing:
                return "error: a finding needs " + ", ".join(missing) + f" (severity: {', '.join(evidence.SEVERITIES)})"
            _add(sess.root, "findings", {"title": item, "severity": severity, "location": location, "proof": proof,
                                         "counterevidence": counterevidence, "note": note})
            return f"recorded finding: [{severity}] {item}"
        if a == "sarif":
            out = evidence.evidence_dir(sess.root) / "notes" / "report.sarif"
            evidence.write_private(out, json.dumps(sarif(sess.root), indent=1))
            return f"SARIF written to {out}"
        return "error: action must be compare, cover, coverage, finding, findings, sarif or playbook"

    return security_report
