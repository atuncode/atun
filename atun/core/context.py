"""ContextGuard: keeps what is sent to the model valid and inside the context window, without mutating stored history.

Budget-driven (repair_tool_pairs, cap_tool_results and friends):
  1. repair      every tool call has a result and every result has a call (providers reject dangling pairs)
  2. cap         each tool result is cut to head+tail
  3. stub        if still over budget, the OLDEST tool results are replaced by a one-line stub
  4. drop        if still over budget, whole oldest turns are dropped (never splitting a call from its results)
"""
from typing import List

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from atun.llm.tokens import CHARS_PER_TOKEN, estimate_tokens, text_of  # noqa: F401  (re-exported for core and tests)

STUB = "[older tool output removed to save context]"
BIG_ARG = 3000                   # a tool-call argument longer than this (a whole document, a long script) is elided once it is old
RECENT = 8                       # the last messages are always sent whole
OLD_RESULT = 1500                # a tool result from an EARLIER turn (a file that was read, a listing) is cut to this: the model can re-read it


def repair_tool_pairs(messages: List[BaseMessage]) -> List[BaseMessage]:
    """Add a synthetic result for dangling calls; drop results whose call is missing."""
    out: List[BaseMessage] = []
    pending: dict = {}
    for m in messages:
        if isinstance(m, ToolMessage):
            if m.tool_call_id in pending:
                pending.pop(m.tool_call_id)
                out.append(m)
            continue                                   # orphan result: drop
        for cid, name in list(pending.items()):        # a non-tool message arrived with calls still open
            out.append(ToolMessage(content="[no result: the call was interrupted]", tool_call_id=cid, name=name))
        pending = {}
        out.append(m)
        if isinstance(m, AIMessage):
            for tc in m.tool_calls or []:
                pending[tc["id"]] = tc["name"]
    for cid, name in pending.items():
        out.append(ToolMessage(content="[no result: the call was interrupted]", tool_call_id=cid, name=name))
    return out


def slim_call(m: AIMessage) -> AIMessage:
    """The same call with its huge arguments shortened: a document written by doc_write/write_file is in the FILE, so the model does not
    need the whole text again in every later request (and it must not retype it: it edits the file)."""
    changed, calls = False, []
    for tc in m.tool_calls or []:
        args = dict(tc.get("args") or {})
        for k, v in args.items():
            if isinstance(v, str) and len(v) > BIG_ARG:
                where = (f"; the full text is in {args['path']} (read it back with read_file)" if args.get("path") else
                         f"; the script is saved in .atun/scripts/{args['save_as']}/ (read it back with read_file)" if args.get("save_as") else "")
                args[k] = f"{v[:300]}\n...[{len(v) - 300:,} more characters omitted from this old message to save context{where}]"
                changed = True
        calls.append({**tc, "args": args})
    return m.model_copy(update={"tool_calls": calls}) if changed else m


def cap_result(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head, tail = int(limit * 0.65), int(limit * 0.25)
    return f"{text[:head]}\n...[{len(text) - head - tail} chars omitted; re-run with a narrower request]...\n{text[-tail:]}"


def ensure_request(msgs: List[BaseMessage], original: List[BaseMessage]) -> List[BaseMessage]:
    """What is sent must contain a user message: chat templates (Qwen's among them) fail with a 500 'no user query found' otherwise.
    If trimming removed them all, put the most recent one from the full history back, right after the system messages."""
    if any(isinstance(m, HumanMessage) for m in msgs):
        return msgs
    last = next((m for m in reversed(original) if isinstance(m, HumanMessage)), None) or HumanMessage(content="Continue the task.")
    lead = sum(1 for m in msgs if isinstance(m, SystemMessage))
    return msgs[:lead] + [last] + msgs[lead:]


def keep_request(messages: List[BaseMessage], cap: int) -> List[BaseMessage]:
    """The last `cap` messages of a history, never without the user message that started the work (a single turn can be longer than cap)."""
    tail = messages[-cap:]
    if any(isinstance(m, HumanMessage) for m in tail):
        return tail
    first = next((m for m in reversed(messages) if isinstance(m, HumanMessage)), None)
    return ([first] + tail) if first is not None else tail


class ContextGuard:
    def __init__(self, budget_tokens: int, max_result_chars: int = 6000, keep_prefix: bool = False):
        self.keep_prefix = keep_prefix                 # the provider bills a repeated prefix at a fraction: do not rewrite old messages while they fit
        self.budget = budget_tokens
        self.max_result = max_result_chars

    def prepare(self, messages: List[BaseMessage]) -> List[BaseMessage]:
        msgs = repair_tool_pairs(list(messages))
        msgs = [ToolMessage(content=cap_result(text_of(m.content), self.max_result), tool_call_id=m.tool_call_id,
                            name=m.name) if isinstance(m, ToolMessage) else m for m in msgs]
        limit = int(self.budget * 0.8)                 # leave room for the answer and tool schemas
        if not (self.keep_prefix and estimate_tokens(msgs) <= limit):
            msgs = [slim_call(m) if isinstance(m, AIMessage) and i < len(msgs) - RECENT else m for i, m in enumerate(msgs)]
            last_human = max((i for i, m in enumerate(msgs) if isinstance(m, HumanMessage)), default=-1)
            msgs = [ToolMessage(content=cap_result(text_of(m.content), OLD_RESULT), tool_call_id=m.tool_call_id, name=m.name)
                    if isinstance(m, ToolMessage) and i < last_human and len(text_of(m.content)) > OLD_RESULT * 1.3 else m
                    for i, m in enumerate(msgs)]
        if estimate_tokens(msgs) > limit:
            for i, m in enumerate(msgs):               # stub oldest tool results first, keep the last few intact
                if estimate_tokens(msgs) <= limit:
                    break
                if isinstance(m, ToolMessage) and i < len(msgs) - 6 and text_of(m.content) != STUB:
                    msgs[i] = ToolMessage(content=STUB, tool_call_id=m.tool_call_id, name=m.name)
        while estimate_tokens(msgs) > limit and len(msgs) > 4:
            smaller = self._drop_oldest_turn(msgs)
            if len(smaller) >= len(msgs):              # nothing more can go without losing the request itself
                break
            msgs = smaller
        return ensure_request(repair_tool_pairs(msgs), messages)

    @staticmethod
    def _drop_oldest_turn(msgs: List[BaseMessage]) -> List[BaseMessage]:
        """Remove everything up to the second human message (a whole turn), keeping system messages."""
        system = [m for m in msgs if isinstance(m, SystemMessage)]
        rest = [m for m in msgs if not isinstance(m, SystemMessage)]
        humans = [i for i, m in enumerate(rest) if isinstance(m, HumanMessage)]
        if len(humans) >= 2:
            return system + rest[humans[1]:]
        if len(rest) > 5 and humans:                   # one long turn (dozens of tool steps): keep the REQUEST and the tail. Without a user message
            return system + [rest[humans[0]]] + rest[-4:]     # the server's chat template refuses the conversation (Qwen: "no user query found")
        return msgs
