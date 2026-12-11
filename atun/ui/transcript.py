"""Collapsed tool activity, like Claude Code: every step is numbered and shown as one header plus one result line; the full
output stays in memory and is expanded on request (/out N), or always (/verbose). Pure text logic, no terminal I/O."""
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

EDIT_TOOLS = {"edit_file", "replace_lines", "multi_edit", "apply_patch", "write_file", "format_code"}
SHELL_TOOLS = {"run_shell", "run_tests", "run_code"}
BAD_START = ("error", "DENIED", "REFUSED", "USER DECLINED", "plan mode")
MAX_DIFF_LINES = 12


@dataclass
class Step:
    n: int
    name: str
    args: dict
    output: str = ""
    diff: List[str] = field(default_factory=list)
    ok: bool = True
    logs: List[Tuple[str, str]] = field(default_factory=list)      # (title, text): the output of something done DURING the step (an installer)


def header(name: str, args: dict) -> str:
    """What the step is, in a few words."""
    a = lambda k, w=70: str(args.get(k, ""))[:w]  # noqa: E731
    if name == "run_shell":
        return "$ " + " ".join(a("command", 90).split())
    if name == "run_tests":
        return "tests " + (a("command") or "(auto-detected)")
    if name == "run_code":
        return f"run {a('language', 12) or 'code'} script"
    if name in ("read_file", "list_dir"):
        return f"{'read' if name == 'read_file' else 'list'} {a('path') or '.'}"
    if name in EDIT_TOOLS:
        return f"edit {a('path') or '(patch)'}"
    if name == "todo_write":
        return "update the task list"                       # the list itself is printed right below: raw `tasks='- [x] ...'` text says nothing
    if name in ("search", "find_symbol", "glob", "kb", "web", "ask_model"):
        return f"{name} {a('pattern') or a('name') or a('query') or a('prompt')}"
    shown = ", ".join(f"{k}={str(v)[:30]!r}" for k, v in list(args.items())[:2])
    return f"{name}({shown})"


def summarize(name: str, output: str) -> Tuple[bool, str, List[str]]:
    """(ok, one-line result, up to 2 excerpt lines shown on failure)."""
    text = output.strip()
    lines = [l for l in text.splitlines() if l.strip()]
    n = len(lines)
    m = re.match(r"\[exit (-?\d+)\]", text)
    if m and name in SHELL_TOOLS | {"bg_start", "git"}:
        code = int(m.group(1))
        body = [l for l in lines[1:] if not l.startswith("[cwd:") and not l.startswith("[relative paths")]
        if code == 0:
            return True, f"exit 0 · {len(body)} line{'s' if len(body) != 1 else ''}", []
        return False, f"exit {code} · {len(body)} line{'s' if len(body) != 1 else ''}", [l.strip()[:110] for l in body[-2:]]
    if text.startswith(BAD_START):
        return False, (lines[0][:100] if lines else "error"), []
    if "[WARNINGS:" in text:                       # doc_write found mistakes in the markup (an image that was not embedded...): say so on the line
        warn = text.split("[WARNINGS:", 1)[1].strip(" ]\n")
        return True, (lines[0][:60] if lines else "done") + " · ⚠ " + warn[:90] + (" … (Ctrl+O)" if len(warn) > 90 else ""), []
    if name in EDIT_TOOLS:
        return True, (lines[0] if lines else "edited") + (f" · {lines[1]}" if n > 1 and len(lines[1]) < 40 else ""), []
    if name == "read_file":
        return True, f"{n} line{'s' if n != 1 else ''}", []
    if name in ("list_dir", "glob", "search", "find_symbol", "kb", "web", "repo_map"):
        return True, f"{n} line{'s' if n != 1 else ''}", []
    first = lines[0][:80] if lines else "(empty)"
    return True, first + (f" · {n} lines" if n > 1 else ""), []


class Transcript:
    def __init__(self) -> None:
        self.steps: List[Step] = []
        self.collapsed = True
        self.current: Optional[Step] = None
        self.turn_start = 0                         # index in `steps` where the latest user turn began

    def begin_turn(self) -> None:
        self.turn_start = len(self.steps)

    def attach(self, title: str, text: str) -> Optional[Step]:
        """Hang a log (the output of an install that ran during a step) on the running step, or the last one."""
        step = self.current or (self.steps[-1] if self.steps else None)
        if step is not None:
            step.logs.append((title, text))
        return step

    def last_turn(self) -> List[Step]:
        return self.steps[self.turn_start:]

    def select(self, spec: str = "") -> List[Step]:
        """Steps named by `/out` arguments: '' = the last turn, 'N' = one, 'A-B' = a range, 'all' = every step. [] when nothing matches."""
        spec = spec.strip().lower()
        if not spec:
            return self.last_turn() or self.steps[-1:]
        if spec == "all":
            return list(self.steps)
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", spec)
        if m:
            lo, hi = sorted((int(m.group(1)), int(m.group(2))))
            return [s for s in self.steps if lo <= s.n <= hi]
        return [s for s in self.steps if spec.isdigit() and s.n == int(spec)]

    def begin(self, name: str, args: dict) -> Step:
        s = Step(len(self.steps) + 1, name, dict(args))
        self.steps.append(s)
        self.current = s
        return s

    def add_diff(self, line: str) -> bool:
        """Attach a diff line to the running step. True when it should be printed now (collapsed mode shows only a head)."""
        if self.current is None:
            return True
        self.current.diff.append(line)
        return (not self.collapsed) or len(self.current.diff) <= MAX_DIFF_LINES

    def finish(self, output: str) -> Tuple[Step, bool, str, List[str], int]:
        """Record the result; returns (step, ok, summary, failure excerpt, diff lines hidden)."""
        s = self.current or self.begin("?", {})
        s.output = output
        s.ok, summary, excerpt = summarize(s.name, output)
        hidden = max(len(s.diff) - MAX_DIFF_LINES, 0) if self.collapsed else 0
        self.current = None
        return s, s.ok, summary, excerpt, hidden

    def get(self, n: Optional[int] = None) -> Optional[Step]:
        if not self.steps:
            return None
        if n is None:
            return self.steps[-1]
        return next((s for s in self.steps if s.n == n), None)

    def full(self, step: Step, limit: int = 250) -> str:
        parts = [f"[{step.n}] {header(step.name, step.args)}"]
        if step.diff:
            parts.append("\n".join(step.diff))
        out = step.output.rstrip()
        lines = out.splitlines()
        parts.append("\n".join(lines[:limit]) + (f"\n... {len(lines) - limit} more lines" if len(lines) > limit else ""))
        for title, text in step.logs:
            body = text.rstrip().splitlines()
            parts.append(f"--- {title} ---\n" + "\n".join(body[-limit:]) + (f"\n... {len(body) - limit} earlier lines" if len(body) > limit else ""))
        return "\n".join(parts)

    def listing(self, last: int = 20) -> List[Tuple[int, bool, str]]:
        return [(s.n, s.ok, header(s.name, s.args)) for s in self.steps[-last:]]

    def stats(self) -> Dict[str, int]:
        return {"steps": len(self.steps), "failed": sum(1 for s in self.steps if not s.ok)}


FOLLOW_NOTE = "following it live: every step's output is shown as it happens (Ctrl+O again to collapse)"
COLLAPSE_NOTE = "collapsed again (Ctrl+O shows the details)"


def expand_press(tr, working: bool):
    """What one Ctrl+O press does -> (print the steps' output?, one-line note).
    Idle: show the last turn's steps. While the agent works the key is a SWITCH: the first press shows what happened so far and then follows the rest
    expanded; the next press only goes back to collapsed (it prints nothing: pressing it twice used to print the same step twice)."""
    if not working:
        return True, ""
    if not tr.collapsed:
        tr.collapsed = True
        return False, COLLAPSE_NOTE
    tr.collapsed = False
    return True, FOLLOW_NOTE
