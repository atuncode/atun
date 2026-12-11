"""Lifecycle hooks with Claude Code's command protocol, so existing hook scripts work unchanged.

Events: PreToolUse, PostToolUse, UserPromptSubmit, SessionStart, Stop.
A hook is a shell command; it receives a JSON object on stdin:
    {"session_id", "cwd", "hook_event_name", "tool_name", "tool_input", "tool_response", "prompt"}
Exit codes: 0 = ok (stdout may be JSON, or plain text added as context for UserPromptSubmit/SessionStart),
            2 = BLOCK (PreToolUse/UserPromptSubmit) with stderr shown to the model; for PostToolUse stderr is feedback,
            other = non-blocking warning shown to the user.
JSON stdout: {"decision":"block","reason":"..."} or {"hookSpecificOutput":{"permissionDecision":"deny|ask",
              "permissionDecisionReason":"...","additionalContext":"..."}}.
Hooks can only TIGHTEN: a hook "allow" is ignored (it can never override a permission rule or a prompt).
"""
import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Optional

EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit", "SessionStart", "Stop")

# our tool names -> the names Claude Code hooks/matchers expect
CLAUDE_NAME = {"run_shell": "Bash", "run_tests": "Bash", "run_code": "Bash", "bg_start": "Bash", "edit_file": "Edit",
               "replace_lines": "Edit", "write_file": "Write", "read_file": "Read", "search": "Grep", "glob": "Glob",
               "list_dir": "LS", "repo_map": "Read", "http_check": "WebFetch", "delegate": "Task",
               "todo_write": "TodoWrite", "bg_stop": "KillShell", "bg_logs": "BashOutput"}


@dataclass
class HookOutcome:
    block: bool = False
    reason: str = ""
    ask: str = ""
    context: str = ""
    feedback: str = ""


def claude_input(tool: str, args: dict, test_cmd: str = "") -> dict:
    """Tool arguments plus the field names Claude Code hooks look for (file_path, old_string, ...)."""
    d = dict(args)
    if tool == "run_tests" and not d.get("command"):
        d["command"] = test_cmd
    if "path" in d:
        d.setdefault("file_path", d["path"])
    if tool == "edit_file":
        d.setdefault("old_string", d.get("old", ""))
        d.setdefault("new_string", d.get("new", ""))
    if tool == "write_file":
        d.setdefault("content", d.get("content", ""))
    return d


def _matches(matcher: str, native: str, claude: str) -> bool:
    if not matcher or matcher == "*":
        return True
    try:
        return bool(re.fullmatch(matcher, native) or re.fullmatch(matcher, claude))
    except re.error:
        return False


def run_hooks(sess, event: str, tool_name: str = "", tool_input: Optional[dict] = None, **extra) -> HookOutcome:
    out = HookOutcome()
    groups = sess.policy.hooks.get(event) if sess.policy else None
    if not groups:
        return out
    cname = CLAUDE_NAME.get(tool_name, tool_name)
    payload = {"session_id": sess.session_id, "cwd": str(sess.root), "hook_event_name": event}
    if tool_name:
        payload["tool_name"] = cname
        payload["tool_input"] = tool_input or {}
    payload.update(extra)
    for g in groups:
        if not isinstance(g, dict):
            continue
        if tool_name and not _matches(g.get("matcher", ""), tool_name, cname):
            continue
        for h in g.get("hooks", []):
            if isinstance(h, dict) and h.get("type", "command") == "command" and h.get("command"):
                _run_one(sess, h, event, payload, out)
                if out.block:
                    return out
    return out


def _fail(sess, h, out: HookOutcome, why: str):
    sess.on_event(f"hook problem ({h['command'][:60]}): {why}")
    if h.get("onError") == "block":            # opt-in fail-closed for security hooks
        out.block, out.reason = True, f"hook failed ({why}) and is configured to block on error"


def _run_one(sess, h, event: str, payload: dict, out: HookOutcome):
    env = {**os.environ, "ATUN_PROJECT_DIR": str(sess.root), "CLAUDE_PROJECT_DIR": str(sess.root)}
    try:
        p = subprocess.run(h["command"], shell=True, input=json.dumps(payload), capture_output=True, text=True,
                           timeout=int(h.get("timeout", 30)), cwd=sess.root, env=env)
    except subprocess.TimeoutExpired:
        return _fail(sess, h, out, "timed out")
    except Exception as e:
        return _fail(sess, h, out, str(e))
    sess.log("hook", hook_event=event, command=h["command"], exit=p.returncode)
    stdout, stderr = (p.stdout or "").strip(), (p.stderr or "").strip()
    if p.returncode == 2:
        if event in ("PreToolUse", "UserPromptSubmit"):
            out.block, out.reason = True, stderr or "blocked by hook"
        else:
            out.feedback += (stderr or "hook flagged a problem") + "\n"
        return
    if p.returncode != 0:
        sess.on_event(f"hook warning ({h['command'][:60]}): exit {p.returncode}: {stderr[:200]}")
        return
    if not stdout:
        return
    try:
        j = json.loads(stdout) if stdout.startswith("{") else None
    except ValueError:
        j = None
    if j is None:
        if event in ("UserPromptSubmit", "SessionStart"):
            out.context += stdout + "\n"
        return
    reason = j.get("reason") or ""
    if j.get("decision") in ("block", "deny"):
        if event in ("PreToolUse", "UserPromptSubmit"):
            out.block, out.reason = True, reason or "blocked by hook"
        else:
            out.feedback += (reason or "hook flagged a problem") + "\n"
    hs = j.get("hookSpecificOutput") or {}
    pd = hs.get("permissionDecision")
    if pd == "deny" and event == "PreToolUse":
        out.block, out.reason = True, hs.get("permissionDecisionReason") or reason or "denied by hook"
    elif pd == "ask":
        out.ask = hs.get("permissionDecisionReason") or reason or "a hook asks for confirmation"
    ctx = hs.get("additionalContext") or j.get("additionalContext")
    if ctx:
        out.context += str(ctx) + "\n"
