"""The live "working" line: spinner + a playful phrase (or what is really happening) + elapsed time + token usage.

Render logic is pure (`render`) so it is testable; `StatusLine` only handles the terminal: it animates on a TTY, prints
nothing fancy when piped, and never fights with other output (`write` clears the line first, `suspended()` pauses it
while a prompt waits for the user)."""
import random
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
FUN = [
    "Smashing pumpkins", "Hard coding", "Rockin' and starting", "Compiling thoughts", "Herding bytes", "Wrangling tokens",
    "Brewing code", "Untangling spaghetti", "Polishing pixels", "Summoning semicolons", "Reticulating splines",
    "Consulting the rubber duck", "Shuffling stack frames", "Taming the null pointer", "Feeding the compiler",
    "Mining for bugs", "Tuning the flux capacitor", "Spinning up neurons", "Crunching the numbers", "Bending bits",
    "Stirring the stack", "Whispering to the GPU", "Chasing off-by-ones", "Rebasing reality",
]
TOOL_LABEL = {
    "read_file": "Reading {path}", "list_dir": "Looking in {path}", "repo_map": "Mapping the project",
    "search": "Searching for {pattern}", "find_symbol": "Looking for {name}", "glob": "Finding {pattern}",
    "edit_file": "Editing {path}", "replace_lines": "Editing {path}", "write_file": "Writing {path}",
    "undo_last_edit": "Undoing the last edit", "run_tests": "Running the tests", "run_shell": "Running {command}", "run_code": "Running a {language} script", "ask_model": "Asking the model",
    "bg_start": "Starting {name}", "bg_logs": "Reading the logs of {name}", "bg_status": "Checking processes",
    "bg_stop": "Stopping {name}", "http_check": "Calling {url}", "todo_write": "Planning", "todo_read": "Checking the plan",
    "ask_user": "Waiting for your answer", "delegate": "Asking a sub-agent",
}


@dataclass
class Progress:
    started: float = field(default_factory=time.time)
    phase: str = "thinking"                 # thinking | tool
    step: int = 0
    tool: str = ""
    tool_args: Dict = field(default_factory=dict)
    tail: str = ""                          # the latest line of output of the command that is running
    tokens_in: int = 0
    tokens_cached: int = 0                  # of tokens_in, served from the provider's prompt cache
    tokens_out: int = 0
    model_seconds: float = 0.0
    tool_calls: int = 0
    seed: int = field(default_factory=lambda: random.randrange(len(FUN)))


def fmt_tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def tool_label(name: str, args: Dict) -> str:
    template = TOOL_LABEL.get(name)
    if not template:
        return f"Running {name}"
    safe = {k: str(v)[:40] for k, v in args.items()}
    try:
        return template.format(**{**{"path": "files", "pattern": "it", "name": "it", "command": "a command", "url": "the server"}, **safe})
    except (KeyError, IndexError):
        return template.split("{")[0].strip() or name


def apply_event(p: Progress, e: dict) -> None:
    kind = e.get("type")
    if kind == "model_start":
        p.phase, p.step = "thinking", e.get("step", p.step + 1)
    elif kind == "model_end":
        p.tokens_in += int(e.get("input", 0))
        p.tokens_cached += int(e.get("cached", 0))
        p.tokens_out += int(e.get("output", 0))
        p.model_seconds += float(e.get("seconds", 0))
    elif kind == "tool_start":
        p.phase, p.tool, p.tool_args, p.tail = "tool", e.get("name", ""), e.get("args", {}) or {}, ""
        p.tool_calls += 1
    elif kind == "tool_output":
        p.tail = " ".join(str(e.get("line", "")).split())
    elif kind == "tool_end":
        p.phase, p.tail = "thinking", ""


def summary(p: Progress, now: Optional[float] = None) -> str:
    secs = (now if now is not None else time.time()) - p.started
    rate = f" · {p.tokens_out / p.model_seconds:.0f} tok/s" if p.model_seconds > 0 and p.tokens_out else ""
    calls = f" · {p.tool_calls} tool call{'s' if p.tool_calls != 1 else ''}" if p.tool_calls else ""
    cached = f" ({100 * p.tokens_cached / p.tokens_in:.0f}% cached)" if p.tokens_cached and p.tokens_in else ""
    return f"{secs:.0f}s · ↑ {p.tokens_in:,}{cached} ↓ {p.tokens_out:,} tokens{calls}{rate}"


def render(p: Progress, now: float, frame: int, fun: bool = True, note: str = "") -> str:
    secs = now - p.started
    if p.phase == "tool":
        label = tool_label(p.tool, p.tool_args)
    elif note and p.step <= 1:
        label = note                                            # e.g. the one-time warm-up the first request waits for
    elif fun:
        label = FUN[(p.seed + p.step + int(secs // 6)) % len(FUN)]
    else:
        label = "Working"
    tokens = f" · ↑ {fmt_tokens(p.tokens_in)} ↓ {fmt_tokens(p.tokens_out)}" if (p.tokens_in or p.tokens_out) else ""
    step = f" · step {p.step}" if p.step > 1 else ""
    line = f"{SPINNER[frame % len(SPINNER)]} {label}… {secs:.0f}s{step}{tokens}"
    if p.tail and p.phase == "tool":                        # what the long command is doing right now, cut to the window
        import shutil
        room = shutil.get_terminal_size((100, 24)).columns - len(line) - 6
        if room > 12:
            line += " · " + (p.tail if len(p.tail) <= room else p.tail[: room - 1] + "…")
    return line


class StatusLine:
    def __init__(self, out=None, enabled: Optional[bool] = None, fun: bool = True, note: Optional[Callable[[], str]] = None,
                 interval: float = 0.12, color: Callable[[str], str] = lambda s: s):
        self.out = out or sys.stdout
        self.enabled = self.out.isatty() if enabled is None else enabled
        self.fun, self.note, self.interval, self.color = fun, note, interval, color
        self.progress = Progress()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._paused = False
        self._drawn = False
        self._thread: Optional[threading.Thread] = None
        self.defer = False                      # True while the user types in the docked input box: messages wait instead of landing on it
        self._pending: list = []

    # ------------------------------------------------------------------ turn lifecycle
    def start(self) -> "StatusLine":
        with self._lock:
            self.progress = Progress()
            self._stop.clear()
        if self.enabled:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="atun-status")
            self._thread.start()
        return self

    def resume(self) -> None:
        """Start animating again WITHOUT resetting the counters (coming back to a turn that kept running while the prompt was free)."""
        if not self.enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="atun-status")
        self._thread.start()

    def stop(self) -> str:
        """End of turn: clear the line and return the one-line summary (the caller prints it after the answer)."""
        self._stop.set()
        if self._thread:
            self._thread.join(1)
            self._thread = None
        with self._lock:
            self._clear()
            return summary(self.progress)

    def update(self, event: dict) -> None:
        with self._lock:
            apply_event(self.progress, event)

    # ------------------------------------------------------------------ output without tearing the status line
    def write(self, text: str) -> None:
        with self._lock:
            if self.defer:
                self._pending.append(text)
                return
            self._clear()
            print(text, file=self.out, flush=True)

    def has_pending(self) -> bool:
        """Lines are waiting because the cursor is in the input box: the box wakes up to print them (live steps while you type)."""
        with self._lock:
            return bool(self._pending)

    def flush(self) -> None:
        """Print what was held back while the input box had the cursor."""
        with self._lock:
            self.defer = False
            pending, self._pending = self._pending, []
        for text in pending:
            self.write(text)

    @contextmanager
    def suspended(self):
        """Pause the animation while something else (a prompt) uses the terminal."""
        with self._lock:
            self._paused = True
            self._clear()
        try:
            yield
        finally:
            with self._lock:
                self._paused = False

    # ------------------------------------------------------------------ internals
    def _clear(self) -> None:
        if self._drawn:
            self.out.write("\r\033[K")
            self.out.flush()
            self._drawn = False

    def _loop(self) -> None:
        frame = 0
        while not self._stop.wait(self.interval):
            with self._lock:
                if self._paused:
                    continue
                line = render(self.progress, time.time(), frame, self.fun, self.note() if self.note else "")
                self.out.write("\r" + self.color(line) + "\033[K")
                self.out.flush()
                self._drawn = True
            frame += 1
