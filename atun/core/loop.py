"""The agent loop: model -> tool calls -> results -> model ... until the model answers or a limit stops it.

Replaces LangGraph's prebuilt ReAct loop so that we control the failure modes that matter for local models:
text tool calls are recovered, context is guarded, and stalls are detected. Stored history is never mutated by
the guard; only what is sent to the model is prepared."""
import os
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from atun.core.context import ContextGuard, text_of
from atun.core.loops import LoopDetector
from atun.core.toolcalls import ToolSpec, extract_text_calls, fit_args, specs_of


class DeadlineReached(Exception):
    """The turn's time limit ended while a reply was still streaming: what arrived is partial and must not be treated as the answer."""


class Hangup(KeyboardInterrupt):
    """The terminal went away (SIGHUP) or the process was told to stop (SIGTERM): keep what was done, save, and leave."""


@dataclass
class LoopResult:
    messages: List[BaseMessage]
    final: str = ""
    stop: str = "done"                 # done | max_steps | tool_budget | loop_detected | timeout | model_error | interrupted | hangup
    error: str = ""
    steps: int = 0
    tool_calls: int = 0
    recovered: int = 0                 # tool calls rescued from plain text
    usage: Dict[str, int] = field(default_factory=lambda: {"input": 0, "output": 0, "calls": 0})


CLOSER = r"(?![^.?!]*\b(?:here|happy|glad|available|know|anything|questions?|aquí|disponible|dudas)\b)"      # "I'll be here if you need anything." closes a reply: it promises no action
PROMISE = re.compile(r"(\blet me\b(?! know)|\bi'?ll\b|\bi will\b|\bi'm going to\b|\bnow i\b|\bnext,? i\b|\bvoy a\b|\bahora voy\b|\bdéjame\b|\bprocedo\b)" + CLOSER + r"[^.?!]*[:.]?\s*$", re.I)

# "On your go I will ..." promises nothing now: it waits for the user. Nudging it ("do it now") would make the model act on a proposal nobody approved.
WAITS = re.compile(r"\b(on your (go|ok(ay)?|approval|confirmation|word)|(if|once|when|after) you (want|like|agree|approve|confirm|choose|decide|say|give)\w*|let me know|tell me (which|if|whether)|"
                   r"shall i|should i|want me to|your call|say the word|si (quieres|apruebas|confirmas)|cuando (me )?(digas|confirmes|apruebes))\b", re.I)


class AgentLoop:
    def __init__(self, llm: Any, tools: list, system: str, *, budget_tokens: int, max_steps: int = 40,
                 max_tool_calls: int = 150, emit: Optional[Callable[[str], None]] = None,
                 deadline: Optional[float] = None, progress: Optional[Callable[[dict], None]] = None,
                 refresh: Optional[Callable[[], Optional[list]]] = None, autoload: Optional[Callable[[str], bool]] = None,
                 on_interrupt: Optional[Callable[[], None]] = None, on_step: Optional[Callable[[List[BaseMessage]], None]] = None,
                 pending_work: Optional[Callable[[], List[str]]] = None, todo_view: Optional[Callable[[], str]] = None, todo_text: Optional[Callable[[], str]] = None, todo_all: bool = False, reply_cap: int = 0, window: int = 0,
                 answer_contract: Optional[Callable[[], str]] = None, keep_prefix: bool = False, wire: Optional[Callable] = None):
        self.llm = llm
        self.tools = {t.name: t for t in tools}
        self.specs: Dict[str, ToolSpec] = specs_of(tools)
        self.system = system
        self.max_steps, self.max_tool_calls = max_steps, max_tool_calls
        self.retry_pause = 4.0                              # seconds before retrying after a crashed model server
        self.deadline = deadline                            # absolute time.time() after which the loop stops
        self.guard = ContextGuard(budget_tokens, keep_prefix=keep_prefix)
        self.emit = emit or (lambda m: None)
        self._progress = progress
        self.bound = llm.bind_tools(tools)
        self.refresh, self.autoload = refresh, autoload        # tool_search support: new tool list when something was loaded; load-on-first-call
        self.on_interrupt = on_interrupt                       # called when the user interrupts: stop what is running (the shell command)
        self.on_step = on_step                                 # called with the messages after every tool round: a crash must not lose the turn
        self.window = window                                   # the model's context window (prompt + reply must fit): tells a full window from a reply cap
        self.reply_cap = reply_cap                             # the most tokens one reply may have (ATUN_MAX_TOKENS): a reply that reaches it was CUT OFF
        self.todo_all = todo_all                               # a resumed task (/continue): its open items count even if this turn has not touched the list yet
        self.turn_start = 0
        self.extensions_left = max(0, int(os.getenv("ATUN_STEP_EXTENSIONS", "2")))     # extra rounds of steps while the task list is open and nothing is failing
        self.todo_text = todo_text                             # the open task list as the model should read it: appended to EVERY request, never stored in the history
        self.wire = wire
        self.answer_contract = answer_contract                 # the response-shape reminder for an advice/pushback turn (core/contract.py); '' for an ordinary task
        self.todo_view = todo_view                             # the list as the person sees it (with each item's current status), shown whenever it makes the model carry on
        self.pending_work = pending_work                       # the unfinished items of the model's own todo list: it may not stop while some are open
        self.partial: Optional[LoopResult] = None              # the work so far, readable even if run() died with an unexpected error
        self.inbox: "queue.Queue[str]" = queue.Queue()         # what the user says WHILE the loop works: seen before the next model call
        self.cancel_event = threading.Event()                  # set from another thread to stop at the next safe point

    def _rebind(self) -> None:
        new = self.refresh() if self.refresh else None
        if new:
            self.tools = {t.name: t for t in new}
            self.specs = specs_of(new)
            self.bound = self.llm.bind_tools(new)

    def _notify(self, event: dict) -> None:
        if self._progress is not None:
            try:
                self._progress(event)
            except Exception:  # a broken progress display must never break the agent
                self._progress = None

    @staticmethod
    def _unread_notice(invalid: list) -> str:
        lines = [f"- {c.get('name') or 'unknown tool'}: {str(c.get('error') or 'the arguments are not valid JSON')[:200]} "
                 f"(received: {str(c.get('args') or '')[:200]!r})" for c in invalid[:4]]
        return ("[system notice] These tool calls were NOT run because their arguments could not be read:\n" + "\n".join(lines)
                + "\nMake them again with valid JSON arguments.")

    # ------------------------------------------------------------------ one tool call
    def _run_tool(self, call: dict) -> str:
        tool = self.tools.get(call["name"])
        if tool is None and self.autoload is not None and self.autoload(call["name"]):     # a deferred tool called by name: load it, then run it
            self._rebind()
            tool = self.tools.get(call["name"])
        if tool is None:
            return f"error: unknown tool '{call['name']}'. Available: {', '.join(sorted(self.tools))}"
        try:
            return text_of(tool.invoke(fit_args(tool, call["args"])))
        except Exception as e:  # a bad argument or a bug in a tool must come back to the model as text (with where it happened), not crash the turn
            from atun.tools.common import arg_error, tool_error
            wrong = arg_error(tool, call["args"], e)             # wrong/missing parameters: say which ones the tool takes
            return wrong or tool_error(e, call["name"])

    def _describe(self, call: dict) -> str:
        args = ", ".join(f"{k}={str(v)[:60]!r}" for k, v in call["args"].items())
        return f"→ {call['name']}({args})"

    CRASH_HINTS = ("unexpected eof", "status code: -1", "connection reset", "connection refused", "runner", "broken pipe")
    REPEAT_HINTS = ("repeat limit", "prediction aborted")        # Ollama cut the reply off: the model was repeating the same tokens
    REPEAT_NUDGE = ("[system notice] Your last reply was cut off because you started repeating the same text over and over. Answer again, "
                    "differently: no long runs of repeated characters, NO ASCII-art drawings (box-drawing lines like ┌──┐ │), keep lines short. "
                    "For a diagram use the diagram tool or a ::: flow block; for a big document write it in parts.")

    # Ollama's parser (Qwen3-Coder writes tool calls as XML) answers HTTP 500 "XML syntax error on line N: element <x> closed by </y>" when the model's tool call
    # is malformed, typically a long file write whose text contains angle brackets. That is the MODEL's formatting slip, not a crash: ask again, shorter.
    MALFORMED_HINTS = ("xml syntax error", "error parsing tool call", "failed to parse tool call", "unexpected end element")
    MALFORMED_NUDGES = (
        "[system notice] The model server could not read your last tool call (it was malformed). Make the same call again but SHORTER: write a file in parts "
        "of at most ~60 lines (write_file part 1, then write_file(append=true) for each next part). Tool arguments are plain text.",
        "[system notice] Your tool call could not be read AGAIN. Now write at most ~30 lines per call, and keep stray angle-bracket tags (<div>, </x>, <T>) out of "
        "the call arguments: put such text in a SEPARATE small part, or describe it instead. Do not repeat the long call.")

    TRANSIENT_STATUS = (408, 409, 429, 500, 502, 503, 504, 529)
    TRANSIENT_TYPES = ("APIConnectionError", "APITimeoutError", "RemoteProtocolError", "ReadError", "ReadTimeout", "ConnectError", "ConnectTimeout")
    TRANSIENT_HINTS = ("peer closed connection", "incomplete chunked read", "server disconnected")
    TRANSIENT_TRIES = 3

    @classmethod
    def is_transient(cls, e: BaseException) -> bool:
        """A failure that the same request may well not meet again. A local server's crash has its own path (CRASH_HINTS)."""
        text = str(e).lower()
        if "insufficient" in text or any(h in text for h in cls.CRASH_HINTS):
            return False
        status = getattr(e, "status_code", None)
        if isinstance(status, int):
            return status in cls.TRANSIENT_STATUS
        return type(e).__name__ in cls.TRANSIENT_TYPES or any(h in text for h in cls.TRANSIENT_HINTS)

    def _retry_transient(self, prepared: List[BaseMessage], error: Exception):
        for n in range(1, self.TRANSIENT_TRIES + 1):
            headers = getattr(getattr(error, "response", None), "headers", None) or {}
            try:
                asked = float(headers.get("retry-after", 0))
            except (TypeError, ValueError):
                asked = 0.0
            wait = min(60.0, max(asked, self.retry_pause * 2 ** (n - 2)))
            if self.deadline is not None and time.time() + wait > self.deadline:
                break
            self._notify({"type": "retry", "reason": f"{type(error).__name__}: trying again in {wait:.0f}s ({n}/{self.TRANSIENT_TRIES})"})
            until = time.time() + wait
            while time.time() < until:
                self._check_cancel()
                time.sleep(max(0.0, min(0.2, until - time.time())))
            try:
                return self._call(prepared)
            except Exception as e:
                if not self.is_transient(e):
                    raise
                error = e
        raise error

    @classmethod
    def is_repetition(cls, e: BaseException) -> bool:
        return any(h in str(e).lower() for h in cls.REPEAT_HINTS)

    @classmethod
    def is_malformed(cls, e: BaseException) -> bool:
        return any(h in str(e).lower() for h in cls.MALFORMED_HINTS)

    def _call(self, prepared: List[BaseMessage]):
        """One request to the model. When the provider can stream (local Ollama, your atun server) the reply is read as it is generated: the user sees
        tokens counting up while it thinks or writes, and a stop (Ctrl+C twice) takes effect within a chunk instead of after the whole reply.
        Providers that cannot stream (and ATUN_STREAM=0) use a plain call, exactly as before."""
        if os.getenv("ATUN_STREAM", "1") == "0" or not hasattr(self.bound, "stream"):
            return self.bound.invoke(prepared)
        acc: Any = None
        text_chars = think_chars = 0
        last = 0.0
        for chunk in self.bound.stream(prepared):
            self._check_cancel()
            acc = chunk if acc is None else acc + chunk
            if self.deadline is not None and time.time() > self.deadline:      # no cap on a reply, so the turn's time limit is what ends a reply that never stops
                raise DeadlineReached("the turn's time limit was reached while the model was still writing")
            text_chars += len(text_of(chunk.content))
            think_chars += len(str((getattr(chunk, "additional_kwargs", None) or {}).get("reasoning_content", "") or ""))
            now = time.time()
            if now - last >= 0.25:
                last = now
                self._notify({"type": "model_tokens", "text_chars": text_chars, "think_chars": think_chars})
        if acc is None:
            raise RuntimeError("the model returned nothing")
        return AIMessage(content=acc.content, tool_calls=list(getattr(acc, "tool_calls", None) or []),
                         invalid_tool_calls=list(getattr(acc, "invalid_tool_calls", None) or []), usage_metadata=getattr(acc, "usage_metadata", None),
                         additional_kwargs=getattr(acc, "additional_kwargs", {}) or {}, response_metadata=getattr(acc, "response_metadata", {}) or {})

    def _invoke(self, messages: List[BaseMessage]):
        """One model call. A crashed local runner (Ollama restarts it on the next request) gets one retry after a pause."""
        prepared = self.guard.prepare(messages)
        if self.wire is not None:                            # before the temporary reminders: a cache breakpoint must sit on what stays
            prepared = self.wire(prepared)
        note = self.todo_text() if self.todo_text is not None else ""
        if note:                                             # the model's own plan must survive trimming and new requests: it is shown again at the end of every call
            prepared = prepared + [HumanMessage(content="[reminder from atun, not from the user] Your task list right now. The user's newest message always comes first: if it "
                                                         "is new work, add it to the list and do it. Otherwise continue with the first item that is not done. Update the list "
                                                         "with todo_write as items finish (change statuses and add what is new; do not rewrite it from memory):\n" + note)]
        contract = self.answer_contract() if self.answer_contract is not None else ""
        if contract:                                         # an advice/pushback turn: the response shape must survive trimming too, so it is re-added every call
            prepared = prepared + [HumanMessage(content=contract)]
        try:
            return self._call(prepared)
        except Exception as e:
            if self.is_malformed(e):                         # keep going by default: ask again, shorter, firmer each time (ATUN_MALFORMED_RETRIES, default 4; 0 = stop at once)
                last, tries = e, max(0, int(os.getenv("ATUN_MALFORMED_RETRIES", "4")))
                for n in range(1, tries + 1):
                    self._notify({"type": "retry", "reason": f"the model server could not read the model's tool call ({n}/{tries}): asking for a shorter one"})
                    try:
                        return self._call(prepared + [HumanMessage(content=self.MALFORMED_NUDGES[0 if n == 1 else 1])])
                    except Exception as e2:
                        if not self.is_malformed(e2):
                            raise
                        last = e2
                raise last from None
            if self.is_repetition(e):                        # retrying the SAME request would loop again: say what went wrong and ask for a different answer
                self._notify({"type": "retry", "reason": "the model got stuck repeating itself; asking it to answer differently"})
                return self._call(prepared + [HumanMessage(content=self.REPEAT_NUDGE)])
            if self.is_transient(e):
                return self._retry_transient(prepared, e)
            if not any(h in str(e).lower() for h in self.CRASH_HINTS):
                raise
            self._notify({"type": "retry", "reason": "the model server restarted; retrying once"})
            time.sleep(self.retry_pause)
            return self._call(prepared)

    # ------------------------------------------------------------------ the loop
    def run(self, messages: List[BaseMessage]) -> LoopResult:
        res = LoopResult(messages=list(messages))
        self.turn_start = len(messages)
        self.partial = res
        try:
            return self._loop(res)
        except KeyboardInterrupt as e:                   # Ctrl+C (or the terminal closing): what was done is kept, what was running is stopped
            if self.on_interrupt is not None:
                try:
                    self.on_interrupt()
                except Exception:
                    pass
            res.stop = "hangup" if isinstance(e, Hangup) else "interrupted"
            res.final = "(stopped: the terminal was closed)" if res.stop == "hangup" else "(interrupted by you)"
            return res

    EXTEND_BY = 20

    CUT_OFF_NUDGE = ("Your last reply was CUT OFF at the length limit before it finished, so nothing was written. Do not repeat the same big call: it will be cut off "
                     "again. Split the work into parts of about 80-100 lines: write_file(path, first part), then write_file(path, next part, append=true) for each following "
                     "part. For a document: write its markdown source that way (guide.md), then build it once with doc_write(path=..., source='guide.md'). The same for any "
                     "long code file. Start with part 1 now, with no plan or preamble.")

    CONTINUE_NUDGE = ("Your answer was CUT OFF at the length limit; its last words were: \u00ab{tail}\u00bb. Continue from exactly there, in the same format, "
                      "without repeating anything and without a preamble. If a lot remains, give the important points first and keep the rest short.")

    def _cut_sizes(self, ai: Any) -> Tuple[str, bool]:
        """(a '[29,000 prompt + 3,700 reply tokens of a 32,768 window]' note, did prompt + reply fill the window?) for a reply that was cut off."""
        use = getattr(ai, "usage_metadata", None) or {}
        p_in, p_out = int(use.get("input_tokens", 0)), int(use.get("output_tokens", 0))
        full = bool(self.window and p_in + p_out >= self.window * 0.93)
        sizes = f" [{p_in:,} prompt + {p_out:,} reply tokens" + (f" of a {self.window:,} window]" if self.window else "]") if p_in or p_out else ""
        return sizes, full

    def _was_cut_off(self, ai: Any) -> bool:
        """Did the reply stop because it hit the length limit (not because the model finished)? A call whose arguments are a whole document is the usual case:
        the provider drops the half-written call and what is left looks like 'it said it would act and did not'."""
        meta = getattr(ai, "response_metadata", None) or {}
        why = str(meta.get("done_reason") or meta.get("finish_reason") or meta.get("stop_reason") or "").lower()
        if why in ("length", "max_tokens", "max_output_tokens"):
            return True
        out = int((getattr(ai, "usage_metadata", None) or {}).get("output_tokens", 0))
        return bool(self.reply_cap and out >= int(self.reply_cap * 0.98))

    def _todo_touched(self, res: LoopResult) -> bool:
        """Did THIS turn write or update the todo list? Open items left from an earlier request must not hijack a new, different one
        ("save this to a file, I'll be back later" is not an order to carry on with last hour's list)."""
        return any(c.get("name") == "todo_write" for m in res.messages[self.turn_start:] for c in (getattr(m, "tool_calls", None) or []))

    def steer(self, text: str) -> None:
        """Pass the user's words to the running loop (any thread): the model sees them before its next step."""
        self.inbox.put(text)

    def cancel(self) -> None:
        self.cancel_event.set()

    def _check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise KeyboardInterrupt                          # the same path as Ctrl+C: what was done is kept, the running command is stopped

    def _loop(self, res: LoopResult) -> LoopResult:
        detector = LoopDetector()
        recent_bad: List[bool] = []                          # was each of the latest tool results a failure? (the detector resets its own count when it nudges)
        asked_halt = False
        wrote_extended = False
        bad_calls = 0
        asked_summary, nudges, total_nudges, calls_at_nudge, cutoffs, asked_budget_summary, asked_step_summary = False, 0, 0, 0, 0, False, False
        answer_prefix = ""                                   # the part of a long answer written before a cut-off: the continuation is appended to it
        kept = ""                                           # the last real answer text: a later empty or one-word reply must not replace it
        sysmsg = SystemMessage(content=self.system)
        while True:
            self._check_cancel()
            if res.steps >= self.max_steps:
                open_items = self.pending_work() if self.pending_work is not None else []
                if (open_items and self.extensions_left > 0 and sum(recent_bad) < 3 and (self.todo_all or self._todo_touched(res))
                        and not asked_step_summary):          # a plan with open items that is going well: more room instead of a dead end
                    self.extensions_left -= 1
                    self.max_steps += self.EXTEND_BY
                    self.emit(f"(step limit reached with {len(open_items)} todo item(s) still open and no failures piling up: {self.EXTEND_BY} more steps, "
                              f"{self.extensions_left} extension(s) left)")
                elif (not asked_step_summary and not wrote_extended and self.extensions_left > 0 and sum(recent_bad) < 3
                        and any(c["name"] in LoopDetector.EDITS for m in res.messages for c in (getattr(m, "tool_calls", None) or []))):
                    wrote_extended = True                      # half-written code is the worst place to stop: one more round, list or no list
                    self.extensions_left -= 1
                    self.max_steps += self.EXTEND_BY
                    self.emit(f"(step limit reached while still working on code it changed: {self.EXTEND_BY} more steps)")
                elif not asked_step_summary:                   # one last chance to report what it found, instead of a dead end with nothing
                    asked_step_summary = True
                    self.emit(f"(step limit of {self.max_steps} reached: asking for a summary before stopping)")
                    res.messages.append(HumanMessage(content="You have reached the step limit for this turn. Do NOT call any more tools. Write your "
                                                              "answer now, in plain words: what you found, what is still unclear or unverified, and "
                                                              "what you would do next. This is your last chance to answer."))
                else:
                    res.stop = "max_steps"
                    res.final = (kept.rstrip() + "\n\n" if kept and len(kept) >= 80 else "") + (
                        f"(stopped: the step limit ({self.max_steps}) was reached even after asking for a summary. /continue tries again.)")
                    return res
            while True:                                      # the user spoke while we were working: tell the model, then carry on
                try:
                    said = self.inbox.get_nowait()
                except queue.Empty:
                    break
                res.messages.append(HumanMessage(content=f"[The user says while you work] {said}\nAnswer or adjust if it matters, then continue the task."))
                self._notify({"type": "user_note", "text": said})
            if self.deadline is not None and time.time() > self.deadline:
                res.stop, res.final = "timeout", "(stopped: time limit reached)"
                return res
            res.steps += 1
            self._notify({"type": "model_start", "step": res.steps})
            t_model = time.time()
            try:
                ai = self._invoke([sysmsg] + res.messages)
            except DeadlineReached:
                res.stop, res.final = "timeout", "(stopped: time limit reached while the model was writing; /continue resumes it)"
                return res
            except Exception as e:  # provider/network failure: keep the progress made so far instead of losing the turn
                res.stop, res.error = ("repetition" if self.is_repetition(e) else "model_error"), f"{type(e).__name__}: {str(e)[:300]}"
                res.final = f"(stopped: the model call failed: {res.error})"
                if self.is_malformed(e):
                    res.final = (f"(stopped: the model server could not read the model's tool call, even after shorter retries: {res.error}. Nothing was lost. /continue tries again; "
                                 f"asking for the file in parts of ~30 lines helps)")
                return res
            usage = getattr(ai, "usage_metadata", None) or {}
            res.usage["input"] += int(usage.get("input_tokens", 0))
            res.usage["output"] += int(usage.get("output_tokens", 0))
            res.usage["calls"] += 1
            self._notify({"type": "model_end", "step": res.steps, "input": int(usage.get("input_tokens", 0)),
                          "cached": int((usage.get("input_token_details") or {}).get("cache_read") or 0),
                          "output": int(usage.get("output_tokens", 0)), "seconds": time.time() - t_model})
            text = text_of(ai.content)
            calls = [dict(c) for c in (ai.tool_calls or [])]
            if not calls:
                found = extract_text_calls(text, self.specs)
                if found:                                    # the model "wrote" a call instead of making one
                    calls = [{"name": f["name"], "args": f["args"], "id": f"recovered-{uuid.uuid4().hex[:8]}",
                              "type": "tool_call"} for f in found]
                    ai = AIMessage(content=text, tool_calls=calls)
                    res.recovered += len(calls)
                    self.emit(f"(recovered {len(calls)} tool call(s) written as text)")
            for c in calls:
                c.setdefault("id", f"call-{uuid.uuid4().hex[:8]}")
            unread = ""
            if getattr(ai, "invalid_tool_calls", None) and not self._was_cut_off(ai):      # arguments that are not valid JSON: the call must not vanish
                unread = self._unread_notice(ai.invalid_tool_calls)
                # it leaves the history: sent back, it would be a call with no result, which providers reject
                extra = {k: v for k, v in ai.additional_kwargs.items() if k != "tool_calls"}
                ai = AIMessage(content=ai.content or ("" if calls else "(a tool call that could not be read)"), tool_calls=calls,
                               additional_kwargs=extra, response_metadata=ai.response_metadata, usage_metadata=ai.usage_metadata)
            if calls:
                answer_prefix = ""                           # it went on working: the half-written answer is superseded
            res.messages.append(ai)
            if calls and text.strip():                       # what it says next to a tool call (the user can be told what it is up to)
                self._notify({"type": "assistant_text", "text": text.strip()})
            if unread and not calls and bad_calls < 3:
                bad_calls += 1
                self._notify({"type": "retry", "reason": f"the model's tool call had unreadable arguments: asking again ({bad_calls}/3)"})
                res.messages.append(HumanMessage(content=unread))
                continue
            if not calls:
                visible = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
                cut = self._was_cut_off(ai)
                if cut and cutoffs < 3:                      # too long for one reply: say so, and do not ask for the same thing again
                    cutoffs += 1
                    sizes, full = self._cut_sizes(ai)
                    long_answer = len(visible) >= 300 or (len(visible) >= 120 and not visible.rstrip().endswith((".", "!", "?", ":", ")", "`")))     # an ANSWER (cut mid-sentence), not
                    #                                                                                                                       a dropped tool call: carry it on, never start over
                    self.emit(f"(its reply was cut off{sizes}: " + ("the conversation filled the model's window, so older steps are trimmed to leave room; " if full else
                                                                      "at the length limit; ") + ("asking it to continue from where it stopped" if long_answer
                                                                                                  else "asking it to write in smaller parts") + f", {cutoffs}/3)")
                    if full:
                        self.guard.budget = max(4000, int(self.guard.budget * 0.6))     # the next request carries less history: the reply gets the room
                    if long_answer:
                        answer_prefix += visible.rstrip() + " "
                        res.messages.append(HumanMessage(content=self.CONTINUE_NUDGE.format(tail=visible[-160:].replace("\n", " "))))
                    else:
                        res.messages.append(HumanMessage(content=self.CUT_OFF_NUDGE))
                    continue
                if cut:                                      # still cut off after the retries: say so NOW (it is the real cause; "done" or "stalled" would be a lie)
                    text = (answer_prefix + text) if answer_prefix else text
                    sizes, full = self._cut_sizes(ai)
                    res.stop = "cut_off"
                    res.final = (text.rstrip() + "\n\n" if text.strip() else "") + (
                        f"(stopped: the reply was cut off{sizes} " + ("because the conversation filled the model's context window: raise ATUN_NUM_CTX on the server and "
                                                                    "ATUN_REMOTE_NUM_CTX here, or /compact. " if full else "at the length limit even after retries. ")
                        + "/continue tries again; asking for the file in parts helps)")
                    return res
                if len(visible) >= max(80, len(kept) // 2):    # the real answer: a later short reply ("Understood, continuing.") never replaces it; a cut-off one is not an answer
                    kept = visible
                open_items = self.pending_work() if self.pending_work is not None else []
                if open_items and not (self.todo_all or self._todo_touched(res)):
                    open_items = []                          # old items from an earlier request: not this turn's business
                if res.tool_calls > calls_at_nudge:          # it did real work since the last nudge: that is progress, not a stall, so the allowance starts again
                    nudges = 0
                promised = bool(res.tool_calls and visible and not visible.endswith("?") and PROMISE.search(visible[-300:])
                                and not WAITS.search(visible[-300:]))
                if promised and nudges < 3 and total_nudges < 12:                 # "Let me rewrite the document:" and then the turn ended: it said it would act and did not
                    nudges, total_nudges, calls_at_nudge = nudges + 1, total_nudges + 1, res.tool_calls
                    self.emit(f"(keeping it going {nudges}/3: it said what it would do next and did nothing)")
                    res.messages.append(HumanMessage(content="You said you would do something next but made no tool call, so nothing happened. Do it now "
                                                              "with a tool call. If you are in fact finished, reply with the summary of what you did instead."))
                    continue
                if open_items and nudges < 3 and total_nudges < 12 and not visible.endswith("?"):      # it wrote a plan and stopped after one step: make it carry on
                    nudges, total_nudges, calls_at_nudge = nudges + 1, total_nudges + 1, res.tool_calls
                    self.emit(f"(keeping it going {nudges}/3: {len(open_items)} todo item(s) still open)")
                    if self.todo_view is not None and self.todo_view():
                        self.emit(self.todo_view())
                    res.messages.append(HumanMessage(content="Your todo list still has unfinished items:\n" + "\n".join(f"- {i}" for i in open_items[:8])
                                                              + "\nDo the next one now (call a tool). Mark an item done only when it is really done; if one cannot be done, "
                                                                "mark it failed with todo_write and say why. Do not stop while items are open."))
                    continue
                if not visible and res.tool_calls and not asked_summary:   # it did the work and said nothing: ask once for the report
                    asked_summary = True
                    self.emit("(it finished without writing an answer: asking it for the report)")
                    res.messages.append(HumanMessage(content="Now write your answer for the user in plain words: what you did, what you found, "
                                                              "whether it is fixed or what is still wrong, and what you suggest next. Do not call tools."))
                    continue
                if answer_prefix:                            # the answer was written in pieces: the user gets it whole
                    text = answer_prefix + text
                    visible = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
                stalled = bool(res.tool_calls) and (promised or (open_items and not visible.endswith("?"))) and (nudges >= 3 or total_nudges >= 12)
                if len(visible) < 80 and len(kept) > max(80, 2 * len(visible)):
                    text = kept                              # it answered properly, then only said "ok" / nothing after a nudge: keep the answer the user is waiting for
                elif total_nudges and len(kept) > max(400, 3 * len(visible)):
                    text = kept + "\n\n" + text             # the full report came first, then a short note after a nudge: the user needs both
                if stalled:                                  # the nudges are used up and it still did not act: say so, do not present its promise as the answer
                    left = f"{len(open_items)} todo item(s) still open" if open_items else "the step it announced is not done"
                    res.final, res.stop = (text.rstrip() + f"\n\n(stopped: the model kept saying what it would do next without doing it; {left}. "
                                           "/continue tries again; asking for smaller steps helps with long documents or files)"), "stalled"
                    return res
                if not self.inbox.empty():
                    # The user steered something while this very reply was being generated: the inbox is only drained at the
                    # top of this loop (just before each model call), so a message that arrived after that drain and before
                    # the model decided it was finished would otherwise sit here, unseen, and be thrown away the moment this
                    # turn returns (steer()'s queue dies with the loop). Go round once more instead of ending the turn: the
                    # drain at the top will pick it up and give the model a chance to answer or adjust before it really stops.
                    continue
                res.final, res.stop = text, "done"
                return res
            verdict = None
            for c in calls:
                self.emit(self._describe(c))
                self._notify({"type": "tool_start", "name": c["name"], "args": c["args"]})
                out = self._run_tool(c)
                self._notify({"type": "tool_end", "name": c["name"], "args": c["args"], "output": out})
                first = out.strip().splitlines()[:1]
                self.emit(f"  ← {first[0][:100] if first else '(empty)'}")
                res.messages.append(ToolMessage(content=out, tool_call_id=c["id"], name=c["name"]))
                res.tool_calls += 1
                seen_now = detector.observe(c["name"], c["args"], out)
                verdict = "halt" if "halt" in (seen_now, verdict) else seen_now or verdict
                recent_bad = (recent_bad + [out.lstrip().startswith(("error", "DENIED", "USER DECLINED", "REFUSED"))])[-6:]
                self._check_cancel()                         # stop here, AFTER this tool's result is recorded: finished work is never thrown away
            if unread:                                       # after the results, so that every call stays next to its own
                res.messages.append(HumanMessage(content=unread))
            self._rebind()                                   # tools loaded by tool_search become callable from the next model call
            if self.on_step is not None:
                try:
                    self.on_step(res.messages)
                except Exception:
                    pass
            if res.tool_calls >= self.max_tool_calls:
                if not asked_budget_summary:                 # one last chance to report what it found, instead of a dead end with nothing
                    asked_budget_summary = True
                    self.emit(f"(tool-call budget of {self.max_tool_calls} reached: asking for a summary before stopping)")
                    res.messages.append(HumanMessage(content="You have reached the limit of tool calls for this turn. Do NOT call any more tools. "
                                                              "Write your answer now, in plain words: what you found, what is still unclear or "
                                                              "unverified, and what you would do next. This is your last chance to answer."))
                    continue
                visible = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
                res.stop = "tool_budget"
                res.final = (visible.rstrip() + "\n\n" if visible else "") + (
                    f"(stopped: the tool-call budget ({self.max_tool_calls}) was reached even after asking for a summary. /continue tries again.)")
                return res
            if verdict == "halt":                            # the same answers 7 times over: ask for the answer once, then end the turn
                if not asked_halt:
                    asked_halt = True
                    self.emit("(it keeps running the same steps: asking for its answer before stopping)")
                    res.messages.append(HumanMessage(content="[system notice] You are going in circles. Do NOT call any more tools. Write your answer now: "
                                                              "what you found, what is unverified, and what you would do next."))
                    continue
                res.stop = "loop_detected"
                res.final = "(stopped: the model kept running the same steps and getting the same results. /continue <what to do differently> resumes it.)"
                return res
            if verdict == "stop":
                # a relapse into the exact step it was already nudged about once: note the lesson and make it try something genuinely different,
                # but never end the TURN over this alone -- only a real resource limit (steps, tool calls, time) should ever require /continue
                self.emit("(it repeated the same step again after already being told to change approach: noting that and continuing, not stopping)")
                res.messages.append(HumanMessage(content="[system notice] You have now repeated the exact same step again, after already being asked "
                                                          "to change approach. In one sentence, note what you already confirmed (so you do not try "
                                                          "it again), then take a GENUINELY different action right now: a different tool, a "
                                                          "different file, or act on what you already learned instead of re-checking it."))
                detector.nudged, detector.repeats, detector.errors = False, 0, 0       # caught again if it relapses a further time, rather than looping on unseen
            if verdict == "nudge":
                self.emit("(stalled: nudging the model to change approach)")
                res.messages.append(HumanMessage(content=detector.message))
