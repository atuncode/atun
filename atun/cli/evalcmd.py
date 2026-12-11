"""`atun eval`: run the model benchmark and save a JSON report."""
import json
import os
import sys
import time
from typing import List, Optional

from atun.config import get_settings, state_dir
from atun.evals.runner import load_tasks, run_suite
from atun.llm.ollama import ensure_ready


def run_eval(runs: int, only: List[str], list_only: bool, model: Optional[str]) -> int:
    if model:
        os.environ["ATUN_MODEL"] = model
    tasks = load_tasks(only=only or None)
    if list_only:
        for t in tasks:
            print(f"{t.id:<14} {t.kind:<8} {t.language:<11} {t.description}")
        return 0
    if not tasks:
        print("no matching tasks", file=sys.stderr)
        return 2
    s = get_settings()
    if not ensure_ready(lambda m: print(f"[atun] {m}", file=sys.stderr)):
        return 2
    label = s.model
    if s.provider == "gemini":
        from atun.llm.factory import gemini_models
        label = "gemini:" + "+".join(gemini_models())                  # the report must name the model that actually answered
    print(f"evaluating {label if s.provider == 'gemini' else s.provider + ':' + s.model} on {len(tasks)} task(s) x {runs} run(s)\n", file=sys.stderr)
    report = run_suite(tasks, runs=runs, model=label, on_event=lambda m: print(f"  {m}", file=sys.stderr, flush=True))
    print("\n" + report.render())
    out = state_dir() / "evals"
    out.mkdir(parents=True, exist_ok=True)
    f = out / f"{time.strftime('%Y%m%d-%H%M%S')}_{label.replace('/', '_').replace(':', '_')}.json"
    f.write_text(json.dumps(report.to_dict(), indent=2))
    print(f"\nreport: {f}")
    return 0 if report.pass_rate > 0 else 1
