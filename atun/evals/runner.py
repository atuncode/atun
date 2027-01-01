"""Eval harness: copy a task into a scratch directory, let the agent work on it, then score it with the task's tests.

Task layout (atun/evals/tasks/<id>/):
    task.json   {kind: fix|feature, language, test_cmd, max_iters, prompt (feature), description}
    files/      the starting project (visible to the agent)
    hidden/     (feature tasks) acceptance tests copied in only AFTER the agent has finished
A task passes when `test_cmd` exits 0 in the final directory, run by the harness (never by the agent).
Runs are isolated from the developer's settings (config/state directories are redirected)."""
import json
import os
import shutil
import statistics
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from atun.core.agent import ProjectAgent
from atun.runtime.session import Session

TASKS_DIR = Path(__file__).parent / "tasks"


@dataclass
class Task:
    id: str
    kind: str
    language: str
    test_cmd: str
    dir: Path
    max_iters: int = 5
    prompt: str = ""
    description: str = ""


@dataclass
class RunResult:
    task: str
    passed: bool
    seconds: float
    stop: str = ""
    edits: int = 0
    tool_calls: int = 0
    recovered: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    iterations: int = 0
    detail: str = ""


def load_tasks(root: Path = TASKS_DIR, only: Optional[List[str]] = None) -> List[Task]:
    tasks = []
    for d in sorted(p for p in root.iterdir() if (p / "task.json").is_file()):
        m = json.loads((d / "task.json").read_text())
        if only and m["id"] not in only:
            continue
        tasks.append(Task(id=m["id"], kind=m["kind"], language=m.get("language", ""), test_cmd=m["test_cmd"], dir=d,
                          max_iters=int(m.get("max_iters", 5)), prompt=m.get("prompt", ""),
                          description=m.get("description", "")))
    return tasks


def verify(test_cmd: str, cwd: Path, timeout: int = 180) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(test_cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)


def run_task(task: Task, llm: Any = None, on_event: Optional[Callable[[str], None]] = None) -> RunResult:
    work = Path(tempfile.mkdtemp(prefix=f"atun-eval-{task.id}-"))
    t0 = time.time()
    sess = Session(root=work, mode="auto")
    try:
        shutil.copytree(task.dir / "files", work, dirs_exist_ok=True)
        agent = ProjectAgent(sess, llm=llm)
        agent.deadline = t0 + int(os.getenv("ATUN_EVAL_TIMEOUT", "420"))   # per-run wall clock
        iterations = 0
        if task.kind == "fix":
            r = agent.fix_loop(task.test_cmd, max_iters=task.max_iters, on_event=on_event)
            iterations = r["iterations"]
        else:
            agent.ask(task.prompt, on_event=on_event, typed=task.prompt)
        if (task.dir / "hidden").is_dir():
            shutil.copytree(task.dir / "hidden", work, dirs_exist_ok=True)
        try:
            proc = verify(task.test_cmd, work)
            passed, detail = proc.returncode == 0, (proc.stdout + proc.stderr)[-400:]
        except subprocess.TimeoutExpired:
            passed, detail = False, "verification timed out"
        last = agent.last
        if last and last.error:
            detail = f"model error: {last.error} | {detail}"
        return RunResult(task=task.id, passed=passed, seconds=round(time.time() - t0, 1),
                         stop=last.stop if last else "", edits=len(sess.edits),
                         tool_calls=agent.total_tool_calls, recovered=agent.total_recovered,
                         tokens_in=agent.usage["input"], tokens_out=agent.usage["output"], iterations=iterations,
                         detail="" if passed else detail)
    except Exception as e:  # a crashing run is a failed run, not a crashed suite
        return RunResult(task=task.id, passed=False, seconds=round(time.time() - t0, 1), stop="crash",
                         detail=f"{type(e).__name__}: {e}")
    finally:
        sess.shutdown()
        shutil.rmtree(work, ignore_errors=True)


@dataclass
class Report:
    model: str
    runs: int
    results: List[RunResult] = field(default_factory=list)

    def by_task(self) -> Dict[str, List[RunResult]]:
        out: Dict[str, List[RunResult]] = {}
        for r in self.results:
            out.setdefault(r.task, []).append(r)
        return out

    @property
    def pass_rate(self) -> float:
        return sum(r.passed for r in self.results) / len(self.results) if self.results else 0.0

    def to_dict(self) -> dict:
        return {"model": self.model, "runs": self.runs, "pass_rate": round(self.pass_rate, 3),
                "results": [asdict(r) for r in self.results]}

    def render(self) -> str:
        rows = [f"{'task':<14} {'pass':>7} {'avg s':>7} {'recovered':>10} {'stops'}"]
        for tid, rs in self.by_task().items():
            stops = ",".join(sorted({r.stop for r in rs if r.stop}))
            rows.append(f"{tid:<14} {sum(r.passed for r in rs)}/{len(rs):<5} {statistics.mean(r.seconds for r in rs):>7.0f} "
                        f"{sum(r.recovered for r in rs):>10} {stops}")
        rows.append(f"\n{self.model}: {sum(r.passed for r in self.results)}/{len(self.results)} runs passed "
                    f"({self.pass_rate:.0%})")
        return "\n".join(rows)


def run_suite(tasks: List[Task], runs: int = 1, model: str = "", llm_factory: Optional[Callable[[], Any]] = None,
              on_event: Optional[Callable[[str], None]] = None) -> Report:
    """Run every task `runs` times. Redirects config/state so the developer's settings never leak into a score."""
    report = Report(model=model, runs=runs)
    saved = {k: os.environ.get(k) for k in ("ATUN_CONFIG_DIR", "ATUN_STATE_DIR", "ATUN_MANAGED_DIR", "ATUN_AUDIT", "ATUN_USAGE_DIR", "GEMINI_API_KEY")}
    from atun.config import get_api_key, state_dir
    os.environ.setdefault("ATUN_USAGE_DIR", str(state_dir() / "usage"))        # API requests of a benchmark count against the REAL daily quota
    if not os.getenv("GEMINI_API_KEY"):
        key = get_api_key("GEMINI_API_KEY", "GOOGLE_API_KEY")                    # read before the config folder is swapped out
        if key:
            os.environ["GEMINI_API_KEY"] = key
    scratch = tempfile.mkdtemp(prefix="atun-eval-env-")
    os.environ.update({"ATUN_CONFIG_DIR": scratch + "/cfg", "ATUN_STATE_DIR": scratch + "/state",
                       "ATUN_MANAGED_DIR": scratch + "/managed", "ATUN_AUDIT": "false"})
    try:
        for task in tasks:
            for i in range(runs):
                if on_event:
                    on_event(f"[{task.id}] run {i + 1}/{runs}")
                res = run_task(task, llm=llm_factory() if llm_factory else None)
                report.results.append(res)
                if on_event:
                    on_event(f"[{task.id}] {'PASS' if res.passed else 'FAIL'} in {res.seconds}s ({res.stop})")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(scratch, ignore_errors=True)
    return report
