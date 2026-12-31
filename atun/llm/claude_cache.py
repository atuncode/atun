"""What goes on the wire to Claude: prompt-cache breakpoints, and no replayed thinking.

The breakpoints are explicit (not the API's automatic one) because atun appends temporary reminders after the history on many requests: the automatic
breakpoint would sit on a reminder that is gone next time, and nothing would be read back. One goes on the system prompt (tools + system), one on the
last message that STAYS in the history.

Thinking blocks are dropped from earlier replies: Claude ties each one to the exact history that produced it, and atun edits that history (the temporary
reminders, context trimming), which the API may reject."""
from typing import Any, List

from langchain_core.messages import AIMessage, BaseMessage, SystemMessage

MARK = {"type": "ephemeral"}
THINKING = ("thinking", "redacted_thinking")


def _marked(m: BaseMessage) -> BaseMessage:
    """A copy of `m` with a breakpoint on its last block (the message itself is left alone: it stays in the history unmarked)."""
    content: Any = m.content
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else [b if isinstance(b, dict) else {"type": "text", "text": b} for b in content]
    if not blocks or (blocks[-1].get("type") == "text" and not blocks[-1].get("text")):       # the API refuses an empty marked block
        return m
    return m.model_copy(update={"content": blocks[:-1] + [{**blocks[-1], "cache_control": MARK}]})


def _without_thinking(m: BaseMessage) -> BaseMessage:
    if not isinstance(m, AIMessage) or not isinstance(m.content, list):
        return m
    kept = [b for b in m.content if not (isinstance(b, dict) and b.get("type") in THINKING)]
    return m if len(kept) == len(m.content) else m.model_copy(update={"content": kept})


def for_claude(messages: List[BaseMessage]) -> List[BaseMessage]:
    out = [_without_thinking(m) for m in messages]
    if out and isinstance(out[0], SystemMessage):
        out[0] = _marked(out[0])
    for i in range(len(out) - 1, 0, -1):
        if not isinstance(out[i], AIMessage):            # the newest user text or tool result
            out[i] = _marked(out[i])
            break
    return out
