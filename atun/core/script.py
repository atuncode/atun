"""LangGraph coding agent: plan -> generate -> execute -> (fail) reflect -> execute ... -> done.

The classic planner / generate / pre-flight / test / reflection graph, with the test being a local sandbox run.
Code is parsed from fenced blocks instead of tool-calls, which
is far more reliable with small local models.
"""
import re
import time
import uuid
from pathlib import Path
from typing import Callable, List, Optional, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from atun.code.languages import get_lang
from atun.config import get_settings
from atun.core import script_prompts as prompts
from atun.llm.factory import get_llm
from atun.security.sandbox import build_and_run

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
_FENCE_RE = re.compile(r"```[a-zA-Z0-9_+-]*\n(.*?)```", re.DOTALL)


class AgentState(TypedDict, total=False):
    task: str
    language: str
    run_id: str
    run_dir: str
    stdin: str
    base_code: str
    plan: str
    code: str
    attempt: int
    max_attempts: int
    last_result: str
    success: bool
    history: List[str]
    events: List[str]


def extract_code(text: str) -> str:
    """Strip <think>, then take the largest fenced block (fallback: whole text)."""
    text = _THINK_RE.sub("", text or "").strip()
    blocks = _FENCE_RE.findall(text)
    if blocks:
        return max(blocks, key=len).strip() + "\n"
    if "```" in text:  # unterminated fence (truncated output)
        return text.split("```", 1)[1].split("\n", 1)[-1].strip() + "\n"
    return text + "\n"


def _text(msg) -> str:
    c = msg.content
    return c if isinstance(c, str) else "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in c)


def build_agent(on_event: Optional[Callable[[str], None]] = None):
    emit = on_event or (lambda m: None)

    def system(lang_name: str) -> SystemMessage:
        lang = get_lang(lang_name)
        return SystemMessage(content=prompts.SYSTEM.format(language=lang.name, hints=lang.hints, fence=lang.fence))

    def ask(lang: str, user: str, caller: str) -> str:
        return _text(get_llm(caller).invoke([system(lang), HumanMessage(content=user)]))

    def plan_node(state: AgentState):
        emit("planning...")
        plan = _THINK_RE.sub("", ask(state["language"], prompts.PLAN.format(task=state["task"]), "plan")).strip()
        emit(f"plan:\n{plan}")
        return {"plan": plan}

    def generate_node(state: AgentState):
        emit("writing code...")
        lang = get_lang(state["language"])
        base = state.get("base_code") or ""
        ctx = prompts.BASE_CTX.format(fence=lang.fence, base=base) if base else ""
        code = extract_code(ask(state["language"], prompts.GENERATE.format(
            task=state["task"], plan=state["plan"], files_ctx=ctx, language=lang.name), "generate"))
        return {"code": code, "attempt": 1, "history": []}

    def execute_node(state: AgentState):
        lang = get_lang(state["language"])
        run_dir = Path(state["run_dir"])
        attempt = state["attempt"]
        (run_dir / lang.src_name).write_text(state["code"])
        (run_dir / f"attempt{attempt}{lang.ext}").write_text(state["code"])
        emit(f"attempt {attempt}: {'build + ' if lang.build else ''}run")
        res = build_and_run(lang, run_dir, stdin=state.get("stdin") or None)
        emit(f"attempt {attempt}: {'OK' if res.ok else 'FAILED'} ({res.phase}, exit={res.exit_code})")
        return {"success": res.ok, "last_result": res.summary()}

    def reflect_node(state: AgentState):
        lang = get_lang(state["language"])
        attempt = state["attempt"]
        hist = state.get("history", []) + [f"attempt {attempt}: {state['last_result'][:600]}"]
        emit(f"debugging attempt {attempt}...")
        code = extract_code(ask(state["language"], prompts.FIX.format(
            task=state["task"], attempt=attempt, code=state["code"], result=state["last_result"],
            history="\n".join(hist[:-1]) or "(none)", fence=lang.fence), "reflect"))
        return {"code": code, "attempt": attempt + 1, "history": hist}

    def route_after_execute(state: AgentState):
        if state.get("success"):
            return END
        if state["attempt"] >= state["max_attempts"]:
            emit("max attempts reached")
            return END
        return "reflect"

    g = StateGraph(AgentState)
    g.add_node("plan", plan_node)
    g.add_node("generate", generate_node)
    g.add_node("execute", execute_node)
    g.add_node("reflect", reflect_node)
    g.add_edge(START, "plan")
    g.add_edge("plan", "generate")
    g.add_edge("generate", "execute")
    g.add_conditional_edges("execute", route_after_execute, {"reflect": "reflect", END: END})
    g.add_edge("reflect", "execute")
    return g.compile(checkpointer=MemorySaver())


def run_task(task: str, language: str = "python", max_attempts: Optional[int] = None, stdin: str = "",
             base_code: str = "", on_event: Optional[Callable[[str], None]] = None) -> dict:
    s = get_settings()
    lang = get_lang(language)
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    run_dir = s.workspace / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "TASK.md").write_text(task)
    agent = build_agent(on_event)
    final = agent.invoke(
        {"task": task, "language": lang.name, "run_id": run_id, "run_dir": str(run_dir), "stdin": stdin, "base_code": base_code,
         "max_attempts": max_attempts or s.max_attempts},
        config={"configurable": {"thread_id": run_id}, "recursion_limit": 60},
    )
    return {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "language": lang.name,
        "success": bool(final.get("success")),
        "attempts": final.get("attempt"),
        "code": final.get("code"),
        "last_result": final.get("last_result"),
    }


def run_code(code: str, language: str = "python", stdin: str = "") -> dict:
    """Execute user-supplied code in the sandbox (no LLM)."""
    lang = get_lang(language)
    s = get_settings()
    run_dir = s.workspace / (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4])
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / lang.src_name).write_text(code)
    res = build_and_run(lang, run_dir, stdin=stdin or None)
    return {"run_dir": str(run_dir), "ok": res.ok, "exit_code": res.exit_code, "stdout": res.stdout,
            "stderr": res.stderr, "timed_out": res.timed_out, "phase": res.phase}
