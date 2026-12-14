"""Work that runs while you do something else: the turn you detached (`/bg` after Ctrl+C) and background agents (`/bg <task>`).

  Job        one run in a worker thread: its result or error, when it started and ended.
  JobManager the list of jobs, numbered for the user (/jobs, /job N, /kill N); a background agent can
             also be named (/bg --fork --name <name>) and addressed later by it (/troupe, /tell <name> ...).
  Approvals  a question a detached worker needs answered (run this command? edit this file?) must not be asked on top of what the user is
             typing: the worker waits, the footer says so, and the question is asked when the user comes back with /fg."""
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional


@dataclass
class Job:
    n: int
    kind: str                                   # "turn" (the conversation's own turn, detached) | "agent" (a background agent)
    title: str
    name: Optional[str] = None                  # a troupe member's address (/troupe, /tell <name> ...); None for an unnamed job
    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: Optional[BaseException] = None
    started: float = field(default_factory=time.time)
    ended: float = 0.0
    agent: Any = None                           # the agent doing the work (activity, steer, cancel)
    announced: bool = False                     # the user has been told it finished
    thread: Optional[threading.Thread] = None

    @property
    def alive(self) -> bool:
        return not self.done.is_set()

    def elapsed(self) -> float:
        return (self.ended or time.time()) - self.started

    def status(self) -> str:
        if self.alive:
            return "running"
        if self.error is not None:
            return "stopped" if isinstance(self.error, KeyboardInterrupt) else "failed"
        return "finished"


class JobManager:
    def __init__(self) -> None:
        self.jobs: List[Job] = []
        self._lock = threading.Lock()

    def start(self, kind: str, title: str, fn: Callable[[], Any], agent: Any = None, name: Optional[str] = None) -> Job:
        with self._lock:
            if name:
                taken = {j.name for j in self.jobs if j.name and j.alive}
                if name in taken:                # two troupe members never share a live address: scout, scout-2, scout-3, ...
                    base, i = name, 2
                    while f"{base}-{i}" in taken:
                        i += 1
                    name = f"{base}-{i}"
            job = Job(len(self.jobs) + 1, kind, title, name=name, agent=agent)
            self.jobs.append(job)

        def run() -> None:
            try:
                job.result = fn()
            except BaseException as e:           # a worker must never die silently: the error is kept for whoever collects the job
                job.error = e
            finally:
                job.ended = time.time()
                job.done.set()
        job.thread = threading.Thread(target=run, daemon=True, name=f"atun-job-{job.n}")
        job.thread.start()
        return job

    def get(self, n: int) -> Optional[Job]:
        return next((j for j in self.jobs if j.n == n), None)

    def by_name(self, name: str) -> Optional[Job]:
        """The troupe member addressed by this name: the most recent, preferring one still alive."""
        matches = [j for j in self.jobs if j.name == name]
        return next((j for j in reversed(matches) if j.alive), matches[-1] if matches else None)

    def roster(self) -> List[Job]:
        """Background agents, named or not, for /troupe."""
        return [j for j in self.jobs if j.kind == "agent"]

    def running(self) -> List[Job]:
        return [j for j in self.jobs if j.alive]

    def unannounced(self) -> List[Job]:
        """Finished background agents the user has not been told about (the detached turn is collected separately)."""
        return [j for j in self.jobs if j.kind == "agent" and not j.alive and not j.announced]

    def kill(self, n: int) -> bool:
        job = self.get(n)
        if job is None or not job.alive:
            return False
        if job.agent is not None:
            job.agent.cancel()
        return True


@dataclass
class _Request:
    label: str
    fn: Callable[..., Any]
    args: tuple
    kwargs: dict
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: Optional[BaseException] = None


class Approvals:
    """Questions for the user that come from a worker thread. While the turn is in the foreground the worker asks directly (the main thread is
    only waiting for it); once it is detached the worker waits here and the question is asked when the user attaches again."""

    def __init__(self) -> None:
        self.detached = False
        self.asking = 0                           # prompts being answered right now (a Ctrl+C must not open a second input then)
        self._q: "queue.Queue[_Request]" = queue.Queue()
        self._lock = threading.Lock()

    def wrap(self, fn: Callable[..., Any], label: str) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if threading.current_thread() is threading.main_thread() or not self.detached:
                return self._ask_now(fn, args, kwargs)
            req = _Request(label, fn, args, kwargs)
            self._q.put(req)
            req.event.wait()                      # the worker is parked until the user answers (or the job is stopped)
            if req.error is not None:
                raise req.error
            return req.result
        return wrapper

    def _ask_now(self, fn: Callable[..., Any], args: tuple, kwargs: dict) -> Any:
        from atun.ui.paste import parked_text
        with self._lock:
            self.asking += 1
        try:
            with parked_text():                   # what you were typing for the agent must not land in the question's line (and comes back to your box after)
                return fn(*args, **kwargs)
        finally:
            with self._lock:
                self.asking -= 1

    def waiting(self) -> Optional[str]:
        """What the parked worker is asking (for the footer), or None."""
        with self._q.mutex:
            return self._q.queue[0].label if self._q.queue else None

    def serve(self) -> int:
        """Ask every parked question now, in the calling (main) thread, and let the workers go on."""
        n = 0
        while True:
            try:
                req = self._q.get_nowait()
            except queue.Empty:
                return n
            try:
                req.result = self._ask_now(req.fn, req.args, req.kwargs)
            except BaseException as e:            # e.g. Ctrl+C at the question: the worker sees it as a refusal to go on
                req.error = e
            finally:
                req.event.set()
            n += 1

    def release_all(self, error: Optional[BaseException] = None) -> None:
        """The job is being stopped: nobody will answer, so wake the parked worker(s) with a refusal."""
        while True:
            try:
                req = self._q.get_nowait()
            except queue.Empty:
                return
            req.error = error or KeyboardInterrupt()
            req.event.set()
