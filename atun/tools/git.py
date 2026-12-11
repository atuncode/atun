"""git: structured, safe access to the repository (status/diff/log/blame/show/branch/commit/pr). Every command goes through the
same permission gate as run_shell, so reads are free and anything that changes the repo follows the approval policy."""
import shlex
from typing import List

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.tools.shell import gated_run

READ_ACTIONS = {"status", "diff", "log", "blame", "show", "branches"}
ACTIONS = READ_ACTIONS | {"commit", "branch", "switch", "pr"}


def build(action: str, path: str = "", rev: str = "", message: str = "", n: int = 15, staged: bool = False,
          start_line: int = 0, end_line: int = 0, name: str = "", body: str = "") -> List[str]:
    """The shell commands for one git action ([] + error as ValueError for bad input)."""
    q = shlex.quote
    if action == "status":
        return ["git status --short --branch"]
    if action == "diff":
        target = f" {q(rev)}" if rev else ""
        return [f"git --no-pager diff --no-color -U3{' --cached' if staged else ''}{target}{' -- ' + q(path) if path else ''}"]
    if action == "log":
        return [f"git --no-pager log --no-color -n {max(1, min(n, 100))} --date=short --pretty=format:'%h %ad %an  %s'"
                f"{' -- ' + q(path) if path else ''}"]
    if action == "show":
        return [f"git --no-pager show --no-color --stat --patch {q(rev or 'HEAD')}{' -- ' + q(path) if path else ''}"]
    if action == "blame":
        if not path:
            raise ValueError("blame needs path")
        rng = f" -L {start_line},{end_line or start_line + 20}" if start_line else ""
        return [f"git --no-pager blame --date=short{rng} -- {q(path)}"]
    if action == "branches":
        return ["git branch --all --verbose --no-color"]
    if action == "switch":
        if not name:
            raise ValueError("switch needs name (a branch; it is created when it does not exist)")
        return [f"git switch {q(name)} 2>/dev/null || git switch -c {q(name)}"]
    if action == "branch":
        if not name:
            raise ValueError("branch needs name")
        return [f"git switch -c {q(name)}"]
    if action == "commit":
        if not message.strip():
            raise ValueError("commit needs a message")
        add = f"git add -- {q(path)}" if path else "git add -A"
        return [f"{add} && git commit -m {q(message)}"]
    if action == "pr":
        if not message.strip():
            raise ValueError("pr needs message (the title)")
        return [f"gh pr create --title {q(message)} --body {q(body or message)}"]
    raise ValueError(f"unknown action {action!r}; use one of {', '.join(sorted(ACTIONS))}")


def make_git_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def git(action: str, path: str = "", rev: str = "", message: str = "", n: int = 15, staged: bool = False,
            start_line: int = 0, end_line: int = 0, name: str = "", body: str = "") -> str:
        """Git. action: status | diff (path, rev, staged) | log (n, path) | show (rev) | blame (path, start_line, end_line) | branches | switch/branch (name) | commit (message, optional path; stages everything otherwise) | pr (message=title, body; needs gh). Changes ask for approval per your mode. Never pushes."""
        if sess.plan_only and action not in READ_ACTIONS:
            return f"plan mode: git {action} is disabled. Describe what you would do instead."
        try:
            cmds = build(action, path, rev, message, n, staged, start_line, end_line, name, body)
        except ValueError as e:
            return f"error: {e}"
        out = ""
        for c in cmds:
            out = gated_run(sess, c, label=f"$ {c}")
        return out
    return [git]
