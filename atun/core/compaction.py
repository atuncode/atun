"""Conversation compaction: replace a long history with a summary so a small context window can keep going.

The model-written summary is not trusted with the facts that must survive: the user's requests (in order) and the documents/files made
in the session with the source each was built from are added by code, so a later "make it better" still knows what "it" is."""
import re
from typing import Any, List, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from atun.core.context import estimate_tokens, text_of

SUMMARY_HEADER = "[Summary of the conversation so far]\n"
ACK = "Understood. I have the context and will continue from there."
AUTO_THRESHOLD = 0.70          # compact when history + system prompt exceed this share of the context budget

SYSTEM = ("You compress a coding-agent session so the work can continue in a fresh context. Be factual and concrete; "
          "never invent files, results or decisions that are not in the transcript.")

PROMPT = """Summarize the session below in at most 450 words, using these headings:
Goal; Decisions made; Documents and files made (exact paths, what each contains, which file it was built from); Commands/tests run and their results; Current state; Open problems; Next steps.
Keep the user's own requirements and corrections as they were worded.
{focus}
Files edited through atun's tools so far: {files}

--- transcript ---
{transcript}"""


def render_transcript(history: List[BaseMessage], limit: int = 18000) -> str:
    lines = []
    for m in history:
        text = text_of(m.content).strip()
        if m.type == "human":
            lines.append(f"USER: {text[:1500]}")
        elif m.type == "ai":
            calls = "; ".join(f"{c['name']}({', '.join(f'{k}={str(v)[:40]!r}' for k, v in c['args'].items())})"
                              for c in getattr(m, "tool_calls", None) or [])
            lines.append(f"ASSISTANT: {text[:800]}" + (f" [tools: {calls}]" if calls else ""))
        elif m.type == "tool":
            lines.append(f"  RESULT: {text[:300]}")
    out = "\n".join(lines)
    return out if len(out) <= limit else "...[earlier part omitted]...\n" + out[-limit:]


def should_compact(history: List[BaseMessage], system_chars: int, budget_tokens: int) -> bool:
    return len(history) > 4 and estimate_tokens(history) + int(system_chars / 3.5) > AUTO_THRESHOLD * budget_tokens


IN_PLACE = """[system notice, not from the user] Stop working and do not call any tool. Summarize the conversation above in at most 450 words, using these headings:
Goal; Decisions made; Documents and files made (exact paths, what each contains, which file it was built from); Commands/tests run and their results; Current state; Open problems; Next steps.
Keep the user's own requirements and corrections as they were worded.
{focus}
Files edited through atun's tools so far: {files}"""
TAIL_TOKENS = 20000             # the last exchange is kept word for word when it is no longer than this


def summarize_in_place(llm: Any, tools: list, prefix: List[BaseMessage], edited_files: List[str], focus: str = "", wire: Any = None) -> str:
    """Ask for the summary on top of the very request the agent has been sending (same system prompt, tools and messages), so the provider
    bills almost all of it as cached. '' when no usable answer comes back: the caller then summarizes a transcript instead."""
    ask = HumanMessage(content=IN_PLACE.format(focus=f"Pay particular attention to: {focus}\n" if focus else "",
                                               files=", ".join(sorted(set(edited_files))) or "(none)"))
    messages = (wire(prefix) if wire else prefix) + [ask]
    try:
        reply = (llm.bind_tools(tools) if tools else llm).invoke(messages)
    except Exception:
        return ""
    return "" if getattr(reply, "tool_calls", None) else text_of(reply.content).strip()


def recent_tail(history: List[BaseMessage]) -> List[BaseMessage]:
    """The messages of the last exchange, from the user's request on; [] when there is none or it is too long to carry."""
    start = next((i for i in range(len(history) - 1, -1, -1) if history[i].type == "human"), -1)
    tail = history[start:] if start > 0 else []
    return tail if tail and estimate_tokens(tail) <= TAIL_TOKENS else []


def summarize(llm: Any, history: List[BaseMessage], edited_files: List[str], focus: str = "") -> str:
    prompt = PROMPT.format(focus=f"Pay particular attention to: {focus}\n" if focus else "",
                           files=", ".join(sorted(set(edited_files))) or "(none)",
                           transcript=render_transcript(history))
    reply = llm.invoke([SystemMessage(content=SYSTEM), HumanMessage(content=prompt)])
    return text_of(reply.content).strip()


REQUESTS_HEADER = "[Your requests so far, in order]"
FILES_HEADER = "[Documents and files made in this session]"
MAX_REQUESTS, REQUEST_CHARS = 14, 500


def user_requests(history: List[BaseMessage]) -> List[str]:
    """What the user asked, oldest first: the human messages (without the project overview prefix), plus the list carried by an earlier summary."""
    out: List[str] = []
    for m in history:
        if m.type != "human":
            continue
        text = text_of(m.content).strip()
        if text.startswith(SUMMARY_HEADER):                         # an earlier compaction: keep the requests it carried
            block = text.split(REQUESTS_HEADER, 1)[-1].split("\n[", 1)[0] if REQUESTS_HEADER in text else ""
            out += [re.sub(r"^- \d+: ", "", ln[:].strip()) for ln in block.splitlines() if re.match(r"^- \d+: ", ln.strip())]
            continue
        if "Request: " in text[:3000] and "\n---\n" in text[:3000]:
            text = text.split("Request: ", 1)[1]
        text = text.split("\n\n[Documents made in this session", 1)[0].strip()      # the reminder atun attaches is not a request
        if text and not text.startswith("The controller verified"):
            out.append(text)
    return out


def compacted(summary: str, requests: Optional[List[str]] = None, artifacts: Optional[List[str]] = None) -> List[BaseMessage]:
    parts = [SUMMARY_HEADER + summary]
    if requests:
        shown = requests[-MAX_REQUESTS:]
        first = len(requests) - len(shown) + 1
        parts.append(REQUESTS_HEADER + "\n" + "\n".join(f"- {first + i}: {' '.join(r.split())[:REQUEST_CHARS]}" for i, r in enumerate(shown)))
    if artifacts:
        parts.append(FILES_HEADER + "\n" + "\n".join(artifacts) + "\nTo change one of them: read its source file, edit it, and regenerate with "
                     "doc_write(path=..., source=..., overwrite=true). Do not start the document over.")
    return [HumanMessage(content="\n\n".join(parts)), AIMessage(content=ACK)]
