"""The single permission gate every command passes through (shell, tests, background processes)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Tuple

from atun.security.jail import path_tokens
from atun.security.permissions import (
    ALLOW,
    ASK,
    DENY,
    approved_by,
    auto_ok,
    classify,
    has_inline_script,
    script_session_ok,
)

if TYPE_CHECKING:
    from atun.runtime.session import Session


def authorize(sess: Session, command: str, why: str = "") -> Tuple[Optional[str], str]:
    """Permission gate for any command. Returns (denial message or None, who approved).
    Order: hard deny-list > deny rules > (ask rules / hook asks) > read-only policy > allow rules > auto mode > approvals."""
    decision, reason = classify(command)
    if decision == DENY:
        sess.log("shell.denied", command=command, reason=reason)
        return f"DENIED: {reason}", "denied"
    rule = sess.policy.decide("Bash", command)
    if rule == "deny":
        sess.log("shell.denied", command=command, reason="permission rule")
        return "DENIED by a permission rule in your settings.", "denied"
    if sess.jail_mode != "off":                       # paths the command reaches outside the project jail
        named = path_tokens(command, sess.cwd or sess.root)
        if named:
            denial = sess.check_paths(named, "read", f"command: {command}",
                                      grant_modes={"read"} if decision == ALLOW else {"read", "write"})
            if denial:
                sess.log("shell.denied", command=command, reason="outside the jail")
                return denial, "denied"
    if why and decision == ASK:                       # atun's own wrapper around a script is not the thing to judge: say what the script is
        reason = why
    force_ask = rule == "ask" or bool(sess._hook_ask)
    if force_ask:
        decision, reason = "ask", (sess._hook_ask or "a permission rule asks before this command")
    mode = "manual" if sess.policy.locked else sess.mode
    if not force_ask:
        if decision == ALLOW:
            return None, "policy"
        if rule == "allow" and not sess.plan_only:
            return None, "rule-allow"
        if mode == "auto" and not sess.plan_only and auto_ok(command):
            return None, "auto-mode"
        if mode in ("auto", "auto-edit") and not sess.plan_only and sess.scripts_approved and has_inline_script(command) and script_session_ok(command):
            return None, "auto-mode-script"
        if approved_by(command, sess.approved):
            return None, "user-always"
    if sess.plan_only:
        return f"plan mode: '{command}' not run ({reason}). Propose it to the user instead.", "plan-mode"
    if sess.confirm is not None:
        if not sess.confirm(command, reason):
            sess.log("shell.declined", command=command, reason=reason)
            return "USER DECLINED this command. Do not retry it; propose an alternative or ask.", "declined"
        return None, "user"
    if force_ask or not sess.allow_mutating:        # an ask holds even with nobody to answer it
        sess.log("shell.denied", command=command, reason="non-interactive")
        return f"DENIED (non-interactive, needs approval): {reason}", "denied"
    return None, "allow-mutating"
