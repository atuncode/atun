"""What the agent is doing right now, kept up to date from the progress events of the loop and readable from any thread.

Used to answer "what are you doing?" without bothering the model, to give the model's side-answer its facts, to show a live line in the footer
while a turn runs in the background, and to describe a finished or stopped job."""
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

READS = {"read_file", "list_dir", "search", "glob", "repo_map", "find_symbol", "kb", "doc_read", "web", "http_check"}
EDITS = {"edit_file", "replace_lines", "write_file", "multi_edit", "apply_patch", "doc_write", "format_code", "diagram", "fetch_file", "browse_save"}
COMMANDS = {"run_shell", "run_tests", "run_code", "bg_start", "bg_stop", "git", "sql", "deps"}


STATUS_QUESTION = re.compile(
    r"\b(status|progress|what(?:'s| is| are)?\s+(?:you|u)(?:'re| are)?\s+doing|what\s+are\s+you\s+up\s+to|how\s+long|how\s+far|still\s+(?:working|running|going|there)|"
    r"are\s+you\s+(?:stuck|done|there|alive|working|ok)|eta|where\s+are\s+you|what(?:'s| is)\s+happening|doing\s+now|report|updates?|"
    r"how(?:'s| is)\s+(?:it|that|this|everything|the\s+\w+)\s+going|how\s+are\s+you\s+(?:doing|getting\s+on)|any\s+(?:news|luck))\b|^\s*[?.!]*\s*$|^(?:so|and|well|hey)\s*\??$", re.I)


WORKING_PHRASES = ("tuna rolling", "swimming upstream", "chasing the school", "reeling it in", "tuna on the grill", "stirring the sea",
                   "fishing for the answer", "cutting the sashimi", "riding the current", "diving deep", "salting the tuna", "casting the net")


def working_phrase(now: float) -> str:
    """A playful line for the footer, changing every few seconds."""
    return WORKING_PHRASES[int(now / 5) % len(WORKING_PHRASES)]


def describe_tool(name: str, args: Dict[str, Any]) -> str:
    a = lambda k, w=70: " ".join(str(args.get(k, "")).split())[:w]  # noqa: E731
    if name == "run_shell":
        return f"running `{a('command', 80)}`"
    if name == "run_tests":
        return f"running the tests {('(' + a('command') + ')') if a('command') else ''}".strip()
    if name == "run_code":
        return f"running a {a('language', 12) or 'code'} script"
    if name in ("read_file", "doc_read"):
        return f"reading {a('path')}"
    if name == "list_dir":
        return f"listing {a('path') or '.'}"
    if name in ("edit_file", "replace_lines", "multi_edit", "write_file", "format_code"):
        return f"editing {a('path')}"
    if name == "doc_write":
        return f"writing the document {a('path')}"
    if name == "diagram":
        return f"drawing {a('path')}"
    if name in ("search", "find_symbol", "glob"):
        return f"searching for {a('pattern') or a('name')}"
    if name == "web":
        return f"searching the web for {a('query')}"
    if name == "browser":
        return f"browser: {a('action', 14)} {a('url') or a('target') or a('text', 40)}".strip()
    if name == "todo_write":
        return "updating the task list"
    if name == "todo_read":
        return "reading the task list"
    if name == "apply_patch":
        return "applying a patch"
    if name == "undo_last_edit":
        return "undoing the last edit"
    if name == "image_read":
        return f"looking at {a('path')}"
    if name == "fetch_file":
        return f"downloading {a('url', 60)}"
    if name == "cloud":
        return f"cloud: {a('action', 10)} {a('provider', 10) or a('what', 12) or a('target', 40)}".strip()
    if name == "git":
        return f"git {a('action', 12) or a('command', 40)}".strip()
    shown = ", ".join(f"{k}={str(v)[:30]!r}" for k, v in list(args.items())[:2])
    return f"{name}({shown})"


def fmt_duration(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}h {s % 3600 // 60}m" if s >= 3600 else f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


@dataclass
class Activity:
    request: str = ""
    started: float = 0.0
    ended: float = 0.0
    step: int = 0
    phase: str = "idle"                       # idle | thinking | tool
    tool: str = ""
    args: Dict[str, Any] = field(default_factory=dict)
    tail: str = ""                            # the latest line of output of the running command
    tokens_in: int = 0
    tokens_out: int = 0
    counts: Dict[str, int] = field(default_factory=lambda: {"reads": 0, "edits": 0, "commands": 0, "other": 0})
    recent: Deque[Tuple[str, bool, str]] = field(default_factory=lambda: deque(maxlen=8))      # (what, ok, result line)
    said: str = ""                            # the latest thing the model said alongside a tool call
    notes: List[str] = field(default_factory=list)       # what the user told it while it worked
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def begin(self, request: str) -> None:
        with self._lock:
            self.request, self.started, self.ended = request, time.time(), 0.0
            self.step, self.phase, self.tool, self.args, self.tail = 0, "thinking", "", {}, ""
            self.tokens_in = self.tokens_out = 0
            self.counts = {"reads": 0, "edits": 0, "commands": 0, "other": 0}
            self.recent.clear()
            self.said, self.notes = "", []

    def finish(self) -> None:
        with self._lock:
            self.phase, self.ended, self.tool, self.tail = "idle", time.time(), "", ""

    def apply(self, ev: Dict[str, Any]) -> None:
        """Feed one progress event of the loop."""
        kind = ev.get("type")
        with self._lock:
            if kind == "model_start":
                self.phase, self.step = "thinking", int(ev.get("step", self.step + 1))
            elif kind == "model_end":
                self.tokens_in += int(ev.get("input", 0))
                self.tokens_out += int(ev.get("output", 0))
            elif kind == "tool_start":
                self.phase, self.tool, self.args, self.tail = "tool", str(ev.get("name", "")), dict(ev.get("args") or {}), ""
            elif kind == "tool_output":
                self.tail = " ".join(str(ev.get("line", "")).split())[:200]
            elif kind == "tool_end":
                name, out = str(ev.get("name", self.tool)), str(ev.get("output", ""))
                bucket = "reads" if name in READS else "edits" if name in EDITS else "commands" if name in COMMANDS else "other"
                self.counts[bucket] += 1
                first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
                ok = not first.startswith(("error", "DENIED", "REFUSED", "USER DECLINED", "plan mode", "[exit 1", "[exit 2", "[TIMEOUT"))
                self.recent.append((describe_tool(name, dict(ev.get("args") or self.args)), ok, first[:90]))
                self.phase, self.tool, self.tail = "thinking", "", ""
            elif kind == "assistant_text":
                self.said = str(ev.get("text", ""))[:400]
            elif kind == "user_note":
                self.notes.append(str(ev.get("text", ""))[:200])

    # ------------------------------------------------------------------ reading it
    @property
    def running(self) -> bool:
        return self.phase != "idle"

    def elapsed(self) -> float:
        return ((self.ended if not self.running and self.ended else time.time()) - self.started) if self.started else 0.0

    def now_line(self) -> str:
        """One short line for the footer: what is happening and the latest output."""
        with self._lock:
            if self.phase == "tool":
                line = describe_tool(self.tool, self.args)
                return f"{line} · {self.tail}" if self.tail else line
            return "thinking" if self.phase == "thinking" else ""

    def report(self, todos: Optional[List[Any]] = None) -> str:
        """The full picture in plain text, with no model involved."""
        with self._lock:
            if not self.started:
                return "Nothing is running."
            state = f"Working for {fmt_duration(self.elapsed())}" if self.running else f"Finished after {fmt_duration(self.elapsed())}"
            lines = [f"{state} on: {self.request[:110]!r}"]
            if self.running:
                lines.append("Now: " + (describe_tool(self.tool, self.args) + (f" — latest output: {self.tail}" if self.tail else "") if self.phase == "tool"
                                       else "thinking about the next step (waiting for the model)"))
            c = self.counts
            lines.append(f"Step {self.step}: {sum(c.values())} tool calls so far ({c['reads']} reads, {c['edits']} edits/writes, {c['commands']} commands"
                         f"{', ' + str(c['other']) + ' other' if c['other'] else ''}) · ↑ {self.tokens_in:,} ↓ {self.tokens_out:,} tokens")
            if self.recent:
                lines.append("Recently: " + " · ".join(f"{'✓' if ok else '✗'} {what}" for what, ok, _r in list(self.recent)[-5:]))
            bad = [(w, r) for w, ok, r in self.recent if not ok]
            if bad:
                lines.append(f"Last problem: {bad[-1][0]}: {bad[-1][1]}")
            if self.said:
                lines.append(f"It last said: {self.said[:200]!r}")
            open_items = [t for t in (todos or []) if isinstance(t, dict) and t.get("status") in ("pending", "doing", "failed")]
            if open_items:
                lines.append("Open to-do items: " + "; ".join(f"{t.get('text', '')[:60]} [{t.get('status')}]" for t in open_items[:6]))
            if self.notes:
                lines.append("You told it: " + " | ".join(self.notes[-3:]))
            return "\n".join(lines)
