"""The project agent: a tool-calling loop over a real project directory (read, analyze, edit, test, debug)."""
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from atun.code.instructions import load_instructions
from atun.code.repomap import repo_map
from atun.code.stack import stack_note
from atun.config import get_settings
from atun.core import compaction
from atun.core.activity import describe_tool
from atun.core.build import BuildMixin
from atun.core.context import ContextGuard, keep_request, text_of
from atun.core.contract import classify_request, contract_for, had_assistant_turn
from atun.core.fixloop import FixLoopMixin
from atun.core.loop import AgentLoop, LoopResult
from atun.core.prompts import CONTEXT_HEADER, PLAN_MODE, SUBCALL_SYSTEM, SYSTEM
from atun.core.sessions import restore_session, save_session
from atun.llm.factory import cheap_prefix, get_llm, is_cloud_api, model_window, per_call_limit, reply_cap, wire_format
from atun.runtime import mcphub
from atun.runtime.session import Session
from atun.security.hooks import run_hooks
from atun.tools.clouddiag import CLOUD_WORDS
from atun.tools.planning import render_todos, todo_view
from atun.tools.registry import DEFERRED as DEFERRED_NAMES
from atun.tools.registry import active_tools, deferred_index, load_tool


def extract_json(text: str):
    """The first valid JSON object/array in `text` (models wrap it in fences or prose), re-serialized; None if there is none."""
    import json
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    for start in [i for i, c in enumerate(t) if c in "[{"][:20]:
        try:
            obj, _ = json.JSONDecoder().raw_decode(t[start:])
            return json.dumps(obj, ensure_ascii=False)
        except ValueError:
            continue
    return None


def provider_error_hint(error: str, provider: str, model: str) -> str:
    """What to do about the usual cloud-API failures, in words a person can act on ('' when the error is not one of them)."""
    e = error.lower()
    name = {"anthropic": "Claude", "openai": "ChatGPT", "gemini": "Gemini", "deepseek": "DeepSeek"}.get(provider, "")
    if not name:
        return ""
    if "subscription_sharing_usage_limit_exceeded" in e:
        return "Your ChatGPT plan's usage limit is reached for now. See and manage it at https://chatgpt.com/settings/usage, wait, or /model local."
    if "subscription_sharing_user_not_eligible" in e:
        return "Your ChatGPT plan cannot be used by apps (Plus or Pro is needed). Use an OpenAI API key instead: `atun login chatgpt`, then choose the API key."
    if "subscription_sharing_unsupported_capability" in e or "chatpass_v2" in e:
        return "OpenAI's ChatGPT-plan path rejected something atun sent (see the message above). Use an OpenAI API key for now and report it."
    if "sign in again" in e or "not signed in to chatgpt" in e or "run `atun login chatgpt`" in e:
        return "Your ChatGPT sign-in is gone or expired: run `atun login chatgpt` (or /login chatgpt)."
    fix = {"anthropic": "`atun setup-provider claude`", "openai": "`atun setup-provider openai`", "gemini": "`atun setup-provider gemini`",
           "deepseek": "`atun setup-provider deepseek`"}[provider]
    if "content exists risk" in e:
        return f"{name}'s content filter blocked this request. Reword it, or /model to another provider for this task."
    if any(w in e for w in ("authentication", "invalid x-api-key", "incorrect api key", "invalid api key", "401", "api key not valid")):
        return f"The {name} key was not accepted (wrong, revoked or expired). Run {fix} to store a new one, or /model local to continue on your machine."
    if any(w in e for w in ("model_not_found", "not_found", "does not exist", "404", "no such model")):
        return f"{name} does not know the model {model!r} (or your account cannot use it). Pick another with /model, or set ATUN_MODEL."
    if any(w in e for w in ("rate_limit", "rate limit", "429", "overloaded", "529", "insufficient_quota", "insufficient balance", "402", "credit balance", "quota")):
        return f"{name} refused the request for now (rate limit, overload or no credit left). Wait a minute and /continue, check your plan's balance, or /model local."
    return ""


RESUME_MARK = "Continue"
STOP_REASONS = {
    "cut_off": "the model's reply was cut off at the length limit (a file or document too long for one call)",
    "stalled": "the model kept saying what it would do next without doing it (often a reply too long for one call)",
    "interrupted": "the user interrupted it (Ctrl+C) before it was finished",
    "hangup": "the terminal was closed while it was working",
    "crashed": "the program ended unexpectedly while it was working (a crash, a kill or a lost connection)",
    "max_steps": "it reached the limit of steps for one turn",
    "tool_budget": "it reached the limit of tool calls for one turn",
    "timeout": "it reached the time limit for one turn",
    "loop_detected": "it kept repeating the same step and getting the same result; a DIFFERENT approach is needed",
    "model_error": "the model call failed (a provider or network error); nothing was lost",
    "repetition": "the local model got stuck repeating the same text and was cut off (a long ASCII drawing is the usual cause): continue WITHOUT ascii-art; use the diagram tool or a ::: flow block, and write long documents in parts",
    "verification_failed": "the controller's checks still fail after the fixes that were tried",
}
MAX_HISTORY_MESSAGES = 160          # hard cap on stored history; the guard trims what is *sent* to the model


def written_by_commands(messages: List[BaseMessage], changes: List[tuple]) -> List[str]:
    """Of the files git says changed, those a command of this turn names (`sed -i x.py`). git also sees what you or another program
    changed meanwhile: checking those ran the whole test suite after a turn that had only started a web server."""
    ran = " ".join(str(c.get("args", {}).get("command") or c.get("args", {}).get("code") or "")
                   for m in messages for c in (getattr(m, "tool_calls", None) or []))
    return [p for mark, p in changes if mark in "+~" and p.rsplit("/", 1)[-1] in ran]


def merge_changes(before: List[tuple], after: List[tuple]) -> List[tuple]:
    """The (marker, path) lists of two rounds as one: a file created then edited is still new."""
    out = {path: mark for mark, path in before}
    for mark, path in after:
        if not (out.get(path) == "+" and mark == "~"):
            out[path] = mark
    return [(mark, path) for path, mark in out.items()]


@dataclass
class Checkpoint:
    """State before one user turn: what /rewind returns to."""
    history: List[BaseMessage]
    edits: int
    prompt: str


def project_context(sess: Session) -> str:
    """Instruction files (managed/user/project, per the `instructionFiles` mode) + a compact repo map."""
    parts = []
    if sess.start_context:
        parts.append("## session context (from hooks)\n" + sess.start_context.strip())
    notes = load_instructions(sess.root, sess.policy.instruction_files, sess.attached)
    if notes:
        parts.append("## project instructions\n" + notes)
    try:
        stack = stack_note(sess.root)
    except Exception:
        stack = ""
    if stack:
        parts.append("## the project's stack and current style\n" + stack)
    try:
        learned = sess.notes.text()
    except Exception:
        learned = ""
    if learned:
        parts.append("## learned notes about this project (from earlier sessions)\n" + learned)
    parts.append("## files and symbols\n" + repo_map(
        sess.root, 1800, deny=lambda rel: sess.policy.decide("Read", rel, str(sess.root / rel)) == "deny"))
    return "\n\n".join(parts)


class ProjectAgent(FixLoopMixin, BuildMixin):
    def __init__(self, sess: Session, max_steps: int = 40, llm: Any = None, persist: bool = False, attach: bool = True):
        self.sess = sess
        self.max_steps = max_steps
        self._llm = llm                                   # injectable for tests / alternative providers
        self.persist = persist                            # save the conversation after every turn
        self.history: List[BaseMessage] = []
        self.checkpoints: List[Checkpoint] = []
        self.last: Optional[LoopResult] = None
        self.usage: Dict[str, int] = {"input": 0, "output": 0, "calls": 0}
        self.total_tool_calls = 0
        self.last_verification: Any = None                # core.verify.Report of the last interactive turn
        self.last_changes: List[tuple] = []              # [(marker, path)] files this turn changed, from git, not from the model
        self.total_recovered = 0
        from atun.core.activity import Activity
        self.activity = Activity()                       # what it is doing now: read by the UI (footer, /status) from any thread
        self.notes: List[str] = []                       # things that happened in the background; the next turn tells the model
        self._running_loop: Optional[AgentLoop] = None
        self._in_ask = False                             # an ask() is under way: a model turn OR the verification between turns (no loop is running then)
        self._cancelled = False                          # stop was asked while no loop was running (verification): ask() honours it at its next step
        self._late_steer: List[str] = []                 # what the user said when no loop could take it (verification, or the last reply was already out)
        self.last_stop = ""                              # why the last turn ended: done | interrupted | max_steps | loop_detected | crashed | verification_failed ...
        self._saved_at = 0.0
        self.session_id = sess.session_id
        self.created = time.time()
        self.title = ""
        self.deadline: Optional[float] = None            # absolute time limit for work in progress (evals, builds)
        self._context_pending = False                     # re-send the project overview (after /compact)
        self.progress_callback: Optional[Callable[[dict], None]] = None   # used when ask() is called from fix/build loops
        from atun.core.userskills import UserSkills
        self.userskills = UserSkills(sess)
        if attach:                                          # a skill's own agent must not take over the session's hooks
            self.userskills.load()
            sess.spawn_agent = self._spawn
            sess.run_skill = self.run_skill
            sess.model_call = self._model_call
        self._mcp_specs, self._mcp_notes = (mcphub.load_specs(sess.root) if attach else ([], []))
        self._mcp_hub: Optional[mcphub.Hub] = None
        self._build()

    def _mcp_start(self) -> None:
        """Connect the configured MCP servers once, at the first turn (not at startup: servers take seconds to start)."""
        if self._mcp_hub is None and self._mcp_specs and not getattr(self, "_mcp_tried", False):
            self._mcp_tried = True
            try:
                self._mcp_hub = mcphub.attach(self.sess, self._mcp_specs)
            except Exception as e:                       # never let a broken server stop the agent
                self.sess.on_event(f"(MCP: could not start: {type(e).__name__}: {str(e)[:100]})")
            if self._mcp_hub is not None:
                bad = [f"{n}: {s}" for n, s in self._mcp_hub.status.items() if not s.startswith("ok")]
                if bad:
                    self.sess.on_event("(MCP: " + "; ".join(bad) + ")")

    def _build(self) -> None:
        """(Re)build the system prompt and tools. The system prompt is STATIC for a session: the model server only
        reuses its cache for an identical prefix, so anything volatile (repo map, instruction files) lives in the first
        user message instead (see ask) and is not refreshed every turn."""
        self.system = SYSTEM.format(root=self.sess.root, mode=PLAN_MODE if self.sess.plan_only else "", deferred=deferred_index(self.sess),
                                  skills=self.userskills.index_line() + mcphub.index_line(self._mcp_specs))
        self.tools = active_tools(self.sess)

    def _refresh_tools(self) -> Optional[list]:
        """The new tool list when the model loaded something with tool_search (None when nothing changed)."""
        if not self.sess.tools_changed:
            return None
        self.sess.tools_changed = False
        self.tools = active_tools(self.sess)
        return self.tools

    def set_plan_only(self, on: bool) -> None:
        self.sess.plan_only = on
        self._build()

    def reset(self) -> None:
        self.history = []
        self.checkpoints = []

    # ------------------------------------------------------------------ while a turn runs (called from another thread)
    @property
    def busy(self) -> bool:
        return self._running_loop is not None or self._in_ask

    def steer(self, text: str) -> bool:
        """Tell the running turn something: the model sees it before its next step. False when nothing is running.
        While the controller verifies (no loop is running) the words are kept and go to the model in its very next request."""
        loop = self._running_loop
        if loop is not None:
            loop.steer(text)
            return True
        if self._in_ask:
            self._late_steer.append(text)
            return True
        return False

    def cancel(self) -> bool:
        """Stop the running turn at the next safe point and kill the command it is running. What was done is kept.
        Also works while the controller is verifying (running tests) between two model turns."""
        loop = self._running_loop
        if loop is None and not self._in_ask:
            return False
        if loop is not None:
            loop.cancel()
        else:
            self._cancelled = True
        self.sess._close_shell()                          # kills the command in flight (a test run during verification, too)
        self.sess.stop_running()                          # and a scanner, which does not run in the shell
        return True

    def side_answer(self, question: str, timeout: float = 75.0) -> str:
        """Answer a question about the running work WITHOUT touching the conversation or the running turn. Status questions are answered from
        the activity record alone (instantly); anything else goes to the model with the facts, and falls back to the facts if it cannot answer."""
        import concurrent.futures

        from atun.core.activity import STATUS_QUESTION
        report = self.activity.report(self.sess.todos)
        if STATUS_QUESTION.search(question) and len(question) < 90:
            return report
        recent = "\n".join(f"{m.type}: {text_of(m.content)[:300]}" for m in self.history[-6:] if text_of(m.content).strip())
        prompt = (f"FACTS about the work in progress:\n{report}\n\nRecent conversation:\n{recent or '(none)'}\n\n"
                  f"The user asks (while you keep working): {question}")
        system = ("You are the voice of a coding agent that is busy with a task. The user asked a question while you work. Answer from the facts "
                  "given, briefly and concretely. If the facts do not say, say you do not know yet. Never claim to have done anything that is not "
                  "in the facts. Do not call tools; do not change the task.")

        def ask() -> str:
            llm = self._llm or get_llm("side")
            return text_of(llm.invoke([SystemMessage(content=system), HumanMessage(content=prompt)]).content).strip()
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            answer = pool.submit(ask).result(timeout=timeout)
            return re.sub(r"<think>.*?</think>", "", answer, flags=re.S).strip() or report
        except Exception as e:
            why = "the model is busy with the main task and did not answer in time" if isinstance(e, concurrent.futures.TimeoutError) else f"{type(e).__name__}"
            return f"{report}\n\n(I could not ask the model: {why}. This is what the activity record says.)"
        finally:
            pool.shutdown(wait=False)

    def _checkpoint(self, messages: List[BaseMessage]) -> None:
        """Called after every tool round: a copy of the turn so far is saved (at most every two seconds), so a crash, a kill or a lost SSH
        connection does not take the whole turn with it."""
        if not self.persist or time.time() - self._saved_at < 2.0:
            return
        self._saved_at = time.time()
        save_session(self, in_progress=True, history=keep_request(messages, MAX_HISTORY_MESSAGES))

    def resume_prompt(self, guidance: str = "") -> str:
        """The request that continues an unfinished task: why it stopped, what is still open, and what the user wants changed."""
        why = STOP_REASONS.get(self.last_stop, "")
        open_todos = [t for t in self.sess.todos if isinstance(t, dict) and t.get("status") in ("pending", "doing", "failed")]
        parts = [f"{RESUME_MARK} the task you were working on, from where it stopped. Do not redo finished work; check the state with the tools first."]
        if why:
            parts.append(f"It stopped because: {why}")
        if self.last_stop == "verification_failed" and self.last_verification is not None:
            parts.append("The checks that still fail:\n" + "\n".join("- " + p for p in self.last_verification.problems[:6]))
        if open_todos:
            parts.append("Open items: " + "; ".join(f"{t.get('text', '')[:80]} [{t.get('status')}]" for t in open_todos[:8]))
        if guidance.strip():
            parts.append("The user adds: " + guidance.strip())
        parts.append("When you finish, report on the WHOLE task, including what was done before it stopped: done, files changed, verified, left.")
        return "\n".join(parts)

    def _spawn(self, task: str) -> str:
        """Read-only sub-agent with a fresh context (the `delegate` tool)."""
        child = Session(root=self.sess.root, mode="manual", plan_only=True, is_child=True,
                        on_event=lambda m: self.sess.on_event("  ↳ " + m))
        try:
            return ProjectAgent(child, max_steps=20, llm=self._llm).ask(task)[:3500]
        finally:
            child.shutdown()

    def run_skill(self, name: str, args: str = "") -> str:
        """Run a registered skill in a FRESH agent on the same session (the `skill` tool and the /skill command)."""
        from atun.core import skills
        if name in ("", "list"):
            extra = self.userskills.describe()
            return "skills (run with skill(name, arguments)):\n" + skills.describe() + ("\n" + extra if extra else "")
        if name in self.userskills.skills:
            return self._run_user_skill(name, args)
        sk = skills.SKILLS.get(name)
        if sk is None:
            return f"error: unknown skill {name!r}; available: {', '.join(skills.names())}"
        if self.sess.in_skill:
            return "error: skills cannot start other skills"
        if sk.mutates and self.sess.plan_only:
            return f"plan mode: the {name} skill changes files and is disabled. Describe what it would do instead."
        child = ProjectAgent(self.sess, max_steps=self.max_steps, llm=self._llm, attach=False)
        child.progress_callback = self.progress_callback
        ask_user = self.sess.ask_user
        approval = (lambda q: str(ask_user(q + " [y/n]")).strip().lower() in ("y", "yes")) if ask_user else None
        self.sess.in_skill = True
        try:
            return sk.run(skills.SkillContext(child, self.sess, lambda m: self.sess.on_event(f"  [{name}] {m}"), approval), args)[:4000]
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:300]}"
        finally:
            self.sess.in_skill = False

    def _run_user_skill(self, name: str, args: str) -> str:
        """A skill folder: its instructions go back to the calling model, or (mode: agent) run in a fresh agent on this session."""
        m = self.userskills.skills[name]
        if m.mutates and self.sess.plan_only:
            return f"plan mode: the {name} skill changes files and is disabled. Describe what it would do instead."
        if self.sess.in_skill:
            return "error: skills cannot start other skills"

        def in_child(prompt: str) -> str:
            child = ProjectAgent(self.sess, max_steps=self.max_steps, llm=self._llm, attach=False)
            child.userskills = self.userskills
            child.progress_callback = self.progress_callback
            self.sess.in_skill = True
            try:
                return child.ask(prompt, on_event=lambda t: self.sess.on_event(f"  [{name}] {t}"))[:4000]
            finally:
                self.sess.in_skill = False
        try:
            return self.userskills.run(name, args, in_child)
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:300]}"

    def _model_call(self, prompt: str, system: str = "", want_json: bool = False, max_tokens: int = 1500) -> str:
        """A focused call to the same model WITHOUT tools: small prompt, own context. Used by ask_model and by scripts
        (through the local bridge). JSON requests are validated and retried once."""
        llm = self._llm or get_llm("subcall")
        msgs: List[BaseMessage] = [SystemMessage(content=system or SUBCALL_SYSTEM), HumanMessage(content=prompt)]
        text = ""
        for _ in range(2):
            try:
                reply = llm.invoke(msgs, **per_call_limit(max_tokens))
            except TypeError:                           # a model object that takes no per-call options
                reply = llm.invoke(msgs)
            usage = getattr(reply, "usage_metadata", None) or {}
            self.usage["input"] += int(usage.get("input_tokens", 0))
            self.usage["output"] += int(usage.get("output_tokens", 0))
            self.usage["calls"] += 1
            text = re.sub(r"<think>.*?</think>", "", text_of(reply.content), flags=re.S).strip()
            if not want_json:
                return text
            parsed = extract_json(text)
            if parsed is not None:
                return parsed
            msgs += [AIMessage(content=text), HumanMessage(content="That was not valid JSON. Reply with ONLY the JSON, no prose.")]
        raise ValueError(f"the model did not return valid JSON: {text[:200]!r}")

    # ------------------------------------------------------------------ long sessions
    def compact(self, focus: str = "") -> str:
        """Summarize the conversation and continue from the summary. Returns the summary ('' if nothing to do)."""
        if len(self.history) < 2:
            return ""
        llm = self._llm or get_llm("compact")
        edited = [str(e[0]) for e in self.sess.edits]
        summary, tail = "", []
        if cheap_prefix():                               # the provider caches a repeated prefix: ask on top of it
            guard = ContextGuard(get_settings().context_tokens, keep_prefix=True)
            prefix = guard.prepare([SystemMessage(content=self.system)] + self.history)
            summary = compaction.summarize_in_place(llm, self.tools, prefix, edited, focus, wire_format())
            tail = compaction.recent_tail(self.history)
        summary = summary or compaction.summarize(llm, self.history, edited, focus)
        self.history = compaction.compacted(summary, compaction.user_requests(self.history), self.sess.artifact_lines()) + tail
        self._context_pending = True                      # the overview went away with the old messages
        return summary

    def warm(self) -> float:
        """Pre-process the static prompt prefix (system + tool descriptions) so the first real request does not pay
        for it. Safe to call from a background thread. Returns the seconds it took."""
        t0 = time.time()
        llm = self._llm or get_llm("warm")
        if hasattr(llm, "quota_report") or is_cloud_api():   # API models (Gemini, Claude, ChatGPT) have no cache to warm and every request costs money or quota
            return 0.0
        bound = llm.bind_tools(self.tools)
        bound.invoke([SystemMessage(content=self.system), HumanMessage(content="Reply with OK.")])
        return time.time() - t0

    def rewind(self, turn: Optional[int] = None) -> str:
        """Return to the state before turn `turn` (1-based; default: the last turn): undo this session's edits made
        since then and drop the conversation after it. Shell-made changes are not tracked and are not undone."""
        if not self.checkpoints:
            return "nothing to rewind"
        idx = len(self.checkpoints) if turn is None else turn
        if not 1 <= idx <= len(self.checkpoints):
            return f"no such turn; choose 1-{len(self.checkpoints)}"
        cp = self.checkpoints[idx - 1]
        undone = []
        while len(self.sess.edits) > cp.edits:
            undone.append(self.sess.undo())
        self.history = list(cp.history)
        del self.checkpoints[idx - 1:]
        return f"rewound to before turn {idx} ({cp.prompt!r}); {len(undone)} edit(s) undone"

    def resume(self, data: dict) -> None:
        restore_session(self, data)

    # ------------------------------------------------------------------ one turn
    def ask(self, text: str, on_event: Optional[Callable[[str], None]] = None,
            on_progress: Optional[Callable[[dict], None]] = None, verify: bool = False, typed: Optional[str] = None) -> str:
        """`typed`: the words a person really typed for this request, the only text a scan target may be read from. Never pass a prompt that
        atun or the model wrote (delegation, fix loop, verifier feedback, skill template).

        One user turn. With verify=True (the interactive REPL) the controller then checks the work (see core/verify.py) and, when
        it finds something broken, sends the findings back to the model ONCE; the report is in `last_verification`."""
        self._in_ask, self._cancelled = True, False
        if typed is not None:
            self.sess.last_user_text = typed
        try:
            return self._ask(text, on_event, on_progress, verify)
        finally:
            self._in_ask = False

    def _ask(self, text: str, on_event: Optional[Callable[[str], None]], on_progress: Optional[Callable[[dict], None]], verify: bool) -> str:
        from atun.core import verify as verifier
        self.last_verification = None
        start = len(self.sess.edits)
        final = self._turn(text, on_event, on_progress)
        report, changes = final, list(self.last_changes)     # the report and the files of the whole request: a fix round must not replace them
        fixes = ""

        def answered() -> str:
            return f"{report}\n\n**After the automatic checks** (this corrects the report above where they differ):\n\n{fixes}" if fixes else report
        if not verify or self.last_stop in ("interrupted", "hangup", "crashed"):
            return final                                  # nothing to check after a turn that was cut short
        emit = on_event or (lambda m: None)
        previous = None
        styled = False
        for attempt in range(3):
            if self._cancelled:                            # the user stopped it while it was being verified
                self.last_stop = "interrupted"
                return answered() + "\n\n(stopped by you during verification; the changes made so far are kept)"
            msgs = self.last.messages if self.last else []
            changed = [str(p) for p, _old in self.sess.edits[start:]] or written_by_commands(msgs, self.last_changes)
            try:
                rep = verifier.run(self.sess, msgs, changed, final, emit, edits_since=start)
            except Exception as e:                       # verification must never lose the answer
                emit(f"(verification skipped: {type(e).__name__})")
                return answered()
            if self._cancelled:
                self.last_stop = "interrupted"
                return answered() + "\n\n(stopped by you during verification; the changes made so far are kept)"
            self.last_verification = rep
            if rep is None:
                break
            problems = list(rep.problems) if rep.failed else []
            if rep.style and not styled:                  # outdated or risky idioms in the lines it just wrote: one round to fix them, never a loop
                styled = True
                problems += ["style, in the code you just wrote (use the current idioms, keep behaviour): " + s_ for s_ in rep.style[:6]]
            if not problems:
                break
            seen = "\n".join(problems)
            if attempt == 2 or seen == previous:           # the same problems again: the model is not getting anywhere, say so instead of looping
                self.last_stop = "verification_failed"
                break
            previous = seen
            emit("(verification found problems: asking the model to fix them once)" if not attempt else
                 "(verification: different problems now; asking the model to fix them once more)")
            final = self._turn(verifier.FEEDBACK.format(problems="\n".join("- " + p for p in problems[:10])), on_event, on_progress)
            fixes = f"{fixes}\n\n{final}".strip()
            changes = merge_changes(changes, self.last_changes)
            self.last_changes = changes
        return answered()

    def _turn(self, text: str, on_event: Optional[Callable[[str], None]] = None,
              on_progress: Optional[Callable[[dict], None]] = None) -> str:
        emit = on_event or (lambda m: None)
        raw = text                                       # before any hook/resume text is appended below
        if (self.sess.todos and not text.startswith((RESUME_MARK, "The controller verified"))
                and all(t.get("status") == "done" for t in self.sess.todos)):
            self.sess.todos.clear()                       # a finished checklist from the LAST task is not this new one's status: don't show it as if it were
        hook = run_hooks(self.sess, "UserPromptSubmit", prompt=text)
        if hook.block:                                    # a hook refused the prompt: the model never sees it
            return f"(blocked by a hook: {hook.reason})"
        if hook.context:
            text = f"{text}\n\n[context from hooks]\n{hook.context.strip()}"
        self._mcp_start()
        if self.userskills.refresh():                     # a skill file changed: pick it up (tools, commands, index) without a restart
            self.sess.loaded_tools &= set(self.sess.extra_deferred) | set(self.sess.mcp_deferred) | set(DEFERRED_NAMES)
        if re.search(r"\b(browser|chrome|chromium|firefox|navigate|screenshot|web ?page|web ?site|localhost:\d+|https?://)", text, re.I):
            load_tool(self.sess, "browser")                # the user asked for a browser: the model must be able to call it right away, not hunt for it
        if CLOUD_WORDS.search(text):
            load_tool(self.sess, "cloud")                  # aws / gcp / terraform work: the cloud debugging tool is ready on the first step
        if re.search(r"\b(docx|word|pdf|pptx|powerpoint|xlsx|spreadsheet|document|documento|informe|report|proposal)\b", text, re.I):
            load_tool(self.sess, "doc_write")              # same for documents: a model that has to hunt for the tool tends to loop on the research instead
        if re.search(r"\b[\w./-]+\.(png|jpe?g|gif|webp|bmp|tiff?)\b|\b(image|imagen|screenshot|captura|foto|photo|picture|ocr)\b", text, re.I):
            load_tool(self.sess, "image_read")             # a picture is mentioned: the model must be able to look at it, not guess its contents
        if re.search(r"\b(pentest|pen.test|nmap|nikto|nuclei|gobuster|ffuf|sqlmap|exploit|vulnerabilit|recon(naissance)?|attack surface|zap)\b", text, re.I):
            load_tool(self.sess, "recon")
            load_tool(self.sess, "security_report")
        if re.search(r"\b(skills?)\b", text, re.I) and re.search(r"\b(create|make|write|build|add|new|crea|crear|haz|escribe)\b", text, re.I):
            load_tool(self.sess, "skill_create")           # asked to make a skill: the model must be able to, not hunt for the tool
        if re.search(r"\b(semgrep|bandit|sast|secret[s]? scan|gitleaks|trufflehog|hardcoded (key|secret|password|token))\b", text, re.I):
            load_tool(self.sess, "sast_scan")
            load_tool(self.sess, "secret_scan")
        if re.search(r"\b(CVE-\d{4}-\d+|GHSA-[\w-]+|cves?|vulnerabilit\w*|advisor(y|ies))\b", text, re.I):
            load_tool(self.sess, "cve")
            load_tool(self.sess, "dep_scan")
        self._build()
        llm = self._llm or get_llm("project")
        if hasattr(llm, "on_notice"):                     # API models: tell the user about pacing, failover and fallbacks
            llm.on_notice = lambda m: emit(f"({m})")
            llm.on_wait = lambda s, why: emit(f"(pacing: waiting {s:.0f}s for the {why} limit)")
        if not self.history or self._context_pending:     # first message of the conversation carries the overview
            overview = project_context(self.sess)
            self._context_pending = False
            message = f"{CONTEXT_HEADER}\n{overview}\n\n---\nRequest: {text}"
        else:
            message = text
        if self.last_stop not in ("", "done") and not text.startswith(("The controller verified", RESUME_MARK)):
            message += f"\n\n[Note: your previous turn did not finish: {STOP_REASONS.get(self.last_stop, self.last_stop)}]"
        if self._late_steer:                               # the user spoke when no loop was listening (verification, or just as the last reply came out)
            message += "\n\n[The user said this while you were finishing; answer or adjust if it matters]\n" + "\n".join(f"- {w}" for w in self._late_steer)
            self._late_steer = []
        if self.notes:                                     # work that finished in the background since the last message
            message += "\n\n[Background work since your last message]\n" + "\n".join(self.notes)
            self.notes = []
        if self.sess.artifacts and not text.startswith("The controller verified"):
            message += ("\n\n[Documents made in this session — words like \"it\" or \"the document\" in the request mean these; change their SOURCE and "
                        "regenerate with doc_write(source=...), do not start over]\n" + "\n".join(self.sess.artifact_lines()))
        if compaction.should_compact(self.history, len(self.system), get_settings().context_tokens):
            emit("(context is filling up: compacting the conversation)")
            self.compact()
        self.checkpoints.append(Checkpoint(list(self.history), len(self.sess.edits), text[:80]))
        self.title = self.title or text[:80]
        user_progress = on_progress or self.progress_callback

        def progress(ev: dict) -> None:
            self.activity.apply(ev)
            if user_progress is not None:
                user_progress(ev)
        self.activity.begin(text if not text.startswith(RESUME_MARK) else "(continuing the previous task)")
        is_internal = text.startswith((RESUME_MARK, "The controller verified"))          # a resume or a verification round-trip is not the user talking
        request_kind = "" if is_internal or not get_settings().answer_contract else classify_request(raw, had_assistant_turn(self.history))
        loop = AgentLoop(llm, self.tools, self.system, budget_tokens=get_settings().context_tokens,
                         refresh=self._refresh_tools, autoload=lambda name: load_tool(self.sess, name),
                         max_steps=self.max_steps, emit=emit, progress=progress,
                         deadline=self.deadline or time.time() + get_settings().turn_timeout,
                         on_interrupt=self.sess._close_shell, on_step=self._checkpoint,
                         pending_work=lambda: [str(t.get("text", "")) for t in self.sess.todos if t.get("status") in ("pending", "doing")],
                         todo_view=lambda: todo_view(self.sess.todos), todo_all=text.startswith(RESUME_MARK), reply_cap=reply_cap(), window=model_window(),
                         todo_text=lambda: render_todos(self.sess.todos) if any(t.get("status") != "done" for t in self.sess.todos) else "",
                         answer_contract=lambda: contract_for(request_kind), keep_prefix=cheap_prefix(), wire=wire_format())
        from atun.runtime import guard as wsguard
        tracked = wsguard.is_repo(self.sess.root)
        before = wsguard.state(self.sess.root) if tracked else {}
        self.sess.on_progress = progress                  # long commands and installers report live output through this
        self._running_loop = loop
        try:
            res = loop.run(self.history + [HumanMessage(content=message)])
        except Exception as e:                            # an unexpected error inside the loop must not throw the turn away
            res = loop.partial or LoopResult(messages=self.history + [HumanMessage(content=message)])
            res.stop, res.error = "crashed", f"{type(e).__name__}: {str(e)[:300]}"
            res.final = f"(stopped: internal error {res.error}. What was done is kept: /continue resumes it)"
            self.sess.log("turn.crashed", error=res.error)
        finally:
            self.sess.on_progress = None
            self._running_loop = None
            self.activity.finish()
            while not loop.inbox.empty():                  # said after the loop's last look at its inbox: not lost, the next request carries it
                try:
                    self._late_steer.append(loop.inbox.get_nowait())
                except Exception:
                    break
        self.last_stop = res.stop
        self.last_changes = wsguard.diff_states(before, wsguard.state(self.sess.root)) if tracked else []
        self.history = keep_request(res.messages, MAX_HISTORY_MESSAGES)
        self.last = res
        for k in self.usage:
            self.usage[k] += res.usage[k]
        self.total_tool_calls += res.tool_calls
        self.total_recovered += res.recovered
        if self.persist:
            save_session(self)                            # (in_progress cleared: the turn is over, however it ended)
        run_hooks(self.sess, "Stop", stop_reason=res.stop)
        if res.stop == "model_error" and "QuotaExhausted" in res.error:
            res.final = ("(every API model is at its limit or unavailable right now. Wait a minute, or switch to the local model "
                         "with /model local and repeat the request.)")
        elif res.stop == "model_error":
            hint = provider_error_hint(res.error, get_settings().provider, get_settings().model)
            if hint:
                res.final = f"(stopped: the model call failed: {res.error})\n{hint}"
        final = re.sub(r"<think>.*?</think>", "", res.final or "", flags=re.S).strip()
        final = re.sub(r"(?:\s*</?tool_call>)+\s*$", "", final)               # a stray tag some local models leave at the end of an answer
        if not final and res.tool_calls:                   # the model never wrote a report: say what happened from the record, not nothing
            done = [describe_tool(c["name"], c["args"]) for m in res.messages[-60:] for c in (getattr(m, "tool_calls", None) or [])][-8:]
            return ("The model finished without writing an answer, so this is only the record of what it did "
                    f"({res.tool_calls} steps, last ones):\n" + "\n".join(f"- {d}" for d in done)
                    + "\n\nAsk it directly: `what did you find and is it fixed?`")
        return final or f"(no final answer; stopped: {res.stop})"
