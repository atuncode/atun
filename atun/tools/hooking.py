"""Wraps every tool with PreToolUse / PostToolUse hooks."""
import functools
import inspect

from atun.security.hooks import claude_input, run_hooks
from atun.security.redact import scrub_output
from atun.tools.shell import detect_test_command


def make_hooked(sess):
    def hooked(fn):
        """Run PreToolUse / PostToolUse hooks around a tool (no-ops when none are configured)."""
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*a, **kw):
            name = fn.__name__
            args = dict(sig.bind_partial(*a, **kw).arguments)
            has = bool(sess.policy.hooks)
            if has:
                pre = run_hooks(sess, "PreToolUse", name,
                                claude_input(name, args, detect_test_command(sess.root) if name == "run_tests" else ""))
                if pre.block:
                    sess.log("tool.blocked_by_hook", tool=name, reason=pre.reason)
                    return f"BLOCKED by a hook: {pre.reason}"
                sess._hook_ask = pre.ask or None
            try:
                res = fn(*a, **kw)
            finally:
                sess._hook_ask = None
            if has:
                post = run_hooks(sess, "PostToolUse", name, claude_input(name, args), tool_response=str(res)[:4000])
                if post.feedback:
                    res = f"{res}\n[hook feedback] {post.feedback.strip()}"
                if post.context:
                    res = f"{res}\n[hook context] {post.context.strip()}"
            return scrub_output(res) if isinstance(res, str) else res
        return wrapper
    return hooked
