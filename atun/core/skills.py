"""Skills: named multi-step workflows that the USER runs as slash commands and the MODEL runs through one tool, `skill(name, args)`.

One registry, one calling convention. A skill runs in a fresh agent (own conversation) on the same session, so the jail, approvals,
safety copies and audit all apply, and the caller's context is not disturbed. Skills cannot call skills (no recursion). Approvals of
product phases stay human: when a model asks to approve, the user is asked."""
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from atun.core.product import NAMES, Product


@dataclass
class Skill:
    name: str
    summary: str
    usage: str
    run: Callable[["SkillContext", str], str]
    mutates: bool = True                 # refused in plan mode


@dataclass
class SkillContext:
    agent: Any                           # a fresh ProjectAgent on the same session
    sess: Any
    emit: Callable[[str], None]
    interactive_approval: Optional[Callable[[str], bool]] = None


def _cost(res: dict) -> str:
    u = res.get("usage") or {}
    return f"cost: {u.get('calls', 0)} model calls, {u.get('input', 0):,} tokens in" if u.get("calls") else ""


def product_skill(ctx: SkillContext, args: str) -> str:
    from atun.tools.files import syntax_check
    from atun.tools.shell import detect_test_command, exit_code, gated_run

    def run_tests() -> tuple:
        cmd = detect_test_command(ctx.sess.root)
        if not cmd:
            return 1, "no test command detected: add a test setup (pytest, npm test, go test, ...)"
        out = gated_run(ctx.sess, cmd)
        code = exit_code(out)
        return (code if code is not None else 1), out
    pr = Product(ctx.agent, ctx.sess, emit=ctx.emit, run_tests=run_tests, syntax=lambda f: syntax_check(ctx.sess, f))
    sub, _, rest = args.strip().partition(" ")
    try:
        if sub in ("", "status"):
            return pr.status()
        if sub == "approve":
            state = pr.load() or {}
            phase = state.get("phase", "?")
            if ctx.interactive_approval is None:
                return f"approval needs the user: ask them to run /product approve after reviewing the phase {phase} files"
            if not ctx.interactive_approval(f"Approve phase {phase} ({NAMES.get(phase, '')})? Review docs/product/ first."):
                return "the user did not approve; do not continue to the next phase"
            return pr.approve()
        if sub == "redo":
            pr.redo(rest.strip().upper())
            return f"phase {rest.strip().upper()} reset; run skill product next"
        if sub in ("next", "run"):
            res = pr.run()
        else:
            idea = rest if sub == "new" else args
            if pr.load() and sub != "new":
                return "a product already exists here (skill product status); use 'new <idea>' to start over"
            if not idea.strip():
                return "usage: product <idea> | status | next | approve | redo A|B|C | new <idea>"
            pr.start(idea)
            res = pr.run()
    except ValueError as e:
        return f"error: {e}"
    lines = [f"phase {res['phase']} ({NAMES.get(res['phase'], '')}): " + ("complete, every check passes" if res["ok"] else f"NOT finished after {res['rounds']} round(s)")]
    lines += [f"  problem: {p}" for p in res["problems"][:10]]
    lines.append(_cost(res))
    lines.append("next: the user reviews the files and approves (skill product approve)" if res["ok"] else "next: skill product next retries with these problems")
    return "\n".join(x for x in lines if x)


def fix_skill(ctx: SkillContext, args: str) -> str:
    from atun.tools.shell import detect_test_command
    cmd = args.strip() or detect_test_command(ctx.sess.root)
    if not cmd:
        return "no test command detected; pass one: skill fix <command>"
    res = ctx.agent.fix_loop(cmd, on_event=ctx.emit)
    head = "PASSED" if res.get("success") else f"NOT fixed ({res.get('reason', 'unknown')})"
    return f"{head} after {res.get('iterations', 0)} iteration(s)\n" + str(res.get("output", ""))[-1200:]


def build_skill(ctx: SkillContext, args: str) -> str:
    if not args.strip():
        return "usage: skill build <what to build>"
    todos = ctx.agent.plan_build(args.strip(), on_event=ctx.emit)
    if not todos:
        return "the model produced no task list; describe the goal more concretely"
    res = ctx.agent.run_build(args.strip(), on_event=ctx.emit)
    return f"planned {len(todos)} task(s); " + (str(res)[:1500] if res else "build finished")


def diagrams_skill(ctx: SkillContext, args: str) -> str:
    """No model needed: redraws what the project already has so pictures follow the code and their saved specs."""
    from atun.tools.diagrams.tools import regenerate
    from atun.tools.registry import make_tools
    return "\n".join(regenerate(ctx.sess, {t.name: t for t in make_tools(ctx.sess)}, args.strip() or None))


SKILLS: Dict[str, Skill] = {s.name: s for s in [
    Skill("diagrams", "redraw every diagram in docs/diagrams from its saved spec, and the package dependency picture from the code (keeps pictures in step)",
          "diagrams [name filter]", diagrams_skill),
    Skill("product", "idea -> requirements -> architecture and components -> contracts and tests, each phase checked by code and approved by the user",
          "product <idea> | status | next | approve | redo A|B|C | new <idea>", product_skill),
    Skill("fix", "run the project's tests, let the model fix failures, re-run until they pass or no progress", "fix [test command]", fix_skill),
    Skill("build", "plan a build as tasks, then implement them one by one with tests", "build <what to build>", build_skill),
]}


def describe() -> str:
    return "\n".join(f"- {s.name}: {s.summary}\n    usage: {s.usage}" for s in SKILLS.values())


def names() -> List[str]:
    return list(SKILLS)
