"""Message-size helpers shared by the context guard (core) and the model router (llm)."""
from typing import List

from langchain_core.messages import BaseMessage

CHARS_PER_TOKEN = 3.5


def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


def estimate_tokens(messages: List[BaseMessage]) -> int:
    chars = 0
    for m in messages:
        chars += len(text_of(m.content)) + 12
        for tc in getattr(m, "tool_calls", None) or []:
            chars += len(str(tc.get("args", ""))) + len(tc.get("name", ""))
    return int(chars / CHARS_PER_TOKEN)
