"""Run the answer-style cases against the CONFIGURED model (your atun server's Qwen, Gemini, local Ollama) and grade them with the rubric.

    python -m evals.answer_style.run --list
    python -m evals.answer_style.run                          # every case once, the way atun answers today
    python -m evals.answer_style.run --runs 3 --only advice-cache,pushback-true
    python -m evals.answer_style.run --variant contract       # the same cases with atun's real answer-contract mechanism (core/contract.py) switched ON
    python -m evals.answer_style.run --compare A.json B.json  # per-type difference between two saved reports

`--variant` only flips atun's own ATUN_ANSWER_CONTRACT setting around each call (on for 'contract', off for 'plain') and runs the question completely
unchanged through the real agent: the actual classifier in core/contract.py decides advice/pushback/task, and the actual per-call reminder in
core/loop.py is what the model sees. This is not an approximation; it is the shipped mechanism, with its default flipped off for the 'plain' baseline.
Like atun's coding evals: each run uses a scratch copy of a tiny project and a scratch config (your settings never leak into a score; only the server login
is carried over). A run that ends on a model error scores 0 and makes the suite exit 1; a reply that was cut off is counted separately, not averaged."""
import argparse
import contextlib
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from langchain_core.messages import AIMessage, HumanMessage

from evals.answer_style.rubric import Score, score, summarize

HERE = Path(__file__).parent
ERROR_STOPS = {"model_error", "timeout", "interrupted", "hangup", "crashed", "crash", "repetition"}



@dataclass
class CaseResult:
    case: str
    type: str
    variant: str
    ratio: float = 0.0
    earned: int = 0
    max: int = 0
    failed: List[str] = field(default_factory=list)
    notes: Dict[str, str] = field(default_factory=dict)
    stop: str = ""
    errored: bool = False
    truncated: bool = False
    seconds: float = 0.0
    tools: List[str] = field(default_factory=list)
    edits: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    answer: str = ""
    scores: Optional[Score] = None


def load_cases(only: Optional[List[str]] = None) -> List[dict]:
    cases = json.loads((HERE / "cases.json").read_text())
    return [c for c in cases if not only or c["id"] in only]


def prompt_for(case: dict, variant: str = "plain") -> str:
    """The question itself never changes between variants: only ATUN_ANSWER_CONTRACT (flipped around the agent.ask() call in run_case) does."""
    return case["prompt"]


@contextlib.contextmanager
def _contract_variant(variant: str) -> Iterator[None]:
    prior = os.environ.get("ATUN_ANSWER_CONTRACT")
    os.environ["ATUN_ANSWER_CONTRACT"] = "1" if variant == "contract" else "0"
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop("ATUN_ANSWER_CONTRACT", None)
        else:
            os.environ["ATUN_ANSWER_CONTRACT"] = prior


def run_case(case: dict, variant: str = "plain", llm: Any = None, timeout: int = 420) -> CaseResult:
    from atun.core.agent import ProjectAgent
    from atun.runtime.session import Session
    res = CaseResult(case["id"], case["type"], variant)
    work = Path(tempfile.mkdtemp(prefix=f"atun-style-{case['id']}-"))
    t0 = time.time()
    sess = Session(root=work, mode="auto")
    try:
        shutil.copytree(HERE / "fixtures" / case["fixture"], work, dirs_exist_ok=True)
        agent = ProjectAgent(sess, llm=llm)
        agent.deadline = t0 + timeout
        agent.history = [(HumanMessage if role == "user" else AIMessage)(content=text) for role, text in case.get("history", [])]
        before = len(agent.history)
        with _contract_variant(variant):
            answer = agent.ask(case["prompt"])
        last = agent.last
        res.stop = last.stop if last else ""
        res.answer, res.edits = answer, len(sess.edits)
        res.tools = [c["name"] for m in (last.messages[before:] if last else []) for c in (getattr(m, "tool_calls", None) or [])]
        res.tokens_in, res.tokens_out = agent.usage["input"], agent.usage["output"]
        res.errored = res.stop in ERROR_STOPS
        res.truncated = res.stop == "cut_off"
    except Exception as e:                                                  # a crashing run is a failed run, not a crashed suite
        res.stop, res.errored, res.answer = "crash", True, f"{type(e).__name__}: {e}"
    finally:
        sess.shutdown()
        shutil.rmtree(work, ignore_errors=True)
    res.seconds = round(time.time() - t0, 1)
    if res.errored:
        res.failed = ["errored"]                                          # scored 0 without grading, like a run the API refused
    else:
        sc = score(case, res.answer, res.tools, res.edits)
        res.scores, res.ratio, res.earned, res.max = sc, sc.ratio, sc.earned, sc.max
        res.failed, res.notes = sc.failed(), {c.name: c.note for c in sc.checks if not c.ok and c.note}
    return res


@contextlib.contextmanager
def isolated_environment() -> Iterator[None]:
    """A scratch config and state, with the model login carried over (the server address and token, the provider and model, a Gemini key)."""
    from atun.config import get_api_key, get_settings, saved_state
    s = get_settings()
    carry = {"ATUN_PROVIDER": s.provider, "ATUN_MODEL": s.model, "ATUN_REMOTE_URL": saved_state("remote_url") or "",
             "ATUN_REMOTE_TOKEN": get_api_key("ATUN_REMOTE_TOKEN") or "", "GEMINI_API_KEY": get_api_key("GEMINI_API_KEY", "GOOGLE_API_KEY") or "",
             "ATUN_REMOTE_NUM_CTX": os.environ.get("ATUN_REMOTE_NUM_CTX") or saved_state("remote_num_ctx") or ""}
    keys = ("ATUN_CONFIG_DIR", "ATUN_STATE_DIR", "ATUN_MANAGED_DIR", "ATUN_AUDIT", "ATUN_ANSWER_CONTRACT", *carry)
    saved = {k: os.environ.get(k) for k in keys}
    scratch = tempfile.mkdtemp(prefix="atun-style-env-")
    os.environ.update({k: str(v) for k, v in carry.items() if v})
    os.environ.update({"ATUN_CONFIG_DIR": scratch + "/cfg", "ATUN_STATE_DIR": scratch + "/state", "ATUN_MANAGED_DIR": scratch + "/managed", "ATUN_AUDIT": "false"})
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(scratch, ignore_errors=True)


def pct(x: float) -> str:
    return "  -  " if x != x else f"{x:>4.0%}"


def render(results: List[CaseResult], model: str, variant: str) -> str:
    graded = [r for r in results if not r.errored and not r.truncated and r.scores is not None]
    summ = summarize([r.scores for r in graded if r.scores])
    rows = [f"{'type':<16}{'n':>3} {'score':>6} {'proposal':>9} {'next':>6} {'tone':>6} {'no-edit':>8} {'verified':>9} {'holds':>6}"]
    for kind, m in summ.items():
        rows.append(f"{kind:<16}{int(m['n']):>3} {pct(m['score']):>6} {pct(m['proposal']):>9} {pct(m['next_step']):>6} {pct(m['tone']):>6} "
                    f"{pct(m['no_edits']):>8} {pct(m['verified']):>9} {pct(m['holds']):>6}")
    overall = sum(r.ratio for r in graded) / len(graded) if graded else 0.0
    errored, cut = [r for r in results if r.errored], [r for r in results if r.truncated]
    rows.append(f"\n{model} [{variant}]: {len(graded)} graded, average {overall:.0%}; {len(errored)} errored (scored 0, suite fails), {len(cut)} cut off (counted apart)")
    weak = sorted(graded, key=lambda r: r.ratio)[:3]
    for r in weak:
        if r.failed:
            rows.append(f"  weakest: {r.case} {r.ratio:.0%} missed: {', '.join(r.failed)}" + (f" ({'; '.join(r.notes.values())[:90]})" if r.notes else ""))
    return "\n".join(rows)


def to_dict(results: List[CaseResult], model: str, variant: str) -> dict:
    rows = [{k: v for k, v in asdict(r).items() if k != "scores"} for r in results]
    graded = [r for r in results if not r.errored and not r.truncated]
    return {"model": model, "variant": variant, "average": round(sum(r.ratio for r in graded) / len(graded), 3) if graded else 0.0,
            "errored": sum(r.errored for r in results), "truncated": sum(r.truncated for r in results), "by_type": summarize([r.scores for r in graded if r.scores]),
            "results": rows}


def _change(x: dict, y: dict, key: str) -> str:
    return f"{x[key]:.0%}->{y[key]:.0%}" if x[key] == x[key] and y[key] == y[key] else "  -  "          # NaN: that check does not apply to this type


def compare(a: dict, b: dict) -> str:
    """Per case type, B minus A (score and the rates the pipeline owns), so a change can be judged by a number."""
    rows = [f"A: {a['model']} [{a['variant']}] {a['average']:.0%}   B: {b['model']} [{b['variant']}] {b['average']:.0%}   change {b['average'] - a['average']:+.0%}",
            f"{'type':<16}{'score':>14}{'proposal':>14}{'next':>14}{'tone':>14}"]
    for kind in sorted(set(a["by_type"]) | set(b["by_type"])):
        x, y = a["by_type"].get(kind), b["by_type"].get(kind)
        if not x or not y:
            rows.append(f"{kind:<16}  only in {'A' if x else 'B'}")
            continue
        rows.append(f"{kind:<16}" + "".join(f"{_change(x, y, k):>14}" for k in ("score", "proposal", "next_step", "tone")))
    return "\n".join(rows)


def main(argv: Optional[List[str]] = None, llm_factory: Any = None) -> int:
    p = argparse.ArgumentParser(prog="evals.answer_style.run", description=__doc__.split("\n")[0])
    p.add_argument("--variant", choices=["plain", "contract"], default="plain")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--only", default="")
    p.add_argument("--list", action="store_true")
    p.add_argument("--compare", nargs=2, metavar=("A.json", "B.json"))
    p.add_argument("--out", default="")
    a = p.parse_args(argv)
    if a.compare:
        print(compare(json.loads(Path(a.compare[0]).read_text()), json.loads(Path(a.compare[1]).read_text())))
        return 0
    cases = load_cases([x for x in a.only.split(",") if x] or None)
    if a.list or not cases:
        for c in cases:
            print(f"{c['id']:<18} {c['type']:<15} {c['prompt'][:70]}")
        return 0 if cases else 2
    from atun.config import get_settings
    model = f"{get_settings().provider}:{get_settings().model}"
    results: List[CaseResult] = []
    with isolated_environment():
        for c in cases:
            for i in range(a.runs):
                r = run_case(c, a.variant, llm=llm_factory() if llm_factory else None)
                results.append(r)
                print(f"[{c['id']}] run {i + 1}/{a.runs}: " + ("ERRORED " + r.stop if r.errored else "cut off" if r.truncated else f"{r.ratio:.0%}")
                      + f" in {r.seconds}s, tools: {','.join(r.tools) or '-'}", file=sys.stderr, flush=True)
    print("\n" + render(results, model, a.variant))
    out = Path(a.out) if a.out else Path(tempfile.gettempdir()) / f"answer_style_{a.variant}_{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(to_dict(results, model, a.variant), indent=1, ensure_ascii=False))
    print(f"\nreport: {out}")
    return 1 if any(r.errored for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
