"""A scripted stand-in for a chat model: returns queued replies, records what it was sent."""
import itertools
from typing import Callable, List, Union

from langchain_core.messages import AIMessage

_ids = itertools.count(1)


def call(name: str, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"c{next(_ids)}", "type": "tool_call"}])


def say(text: str) -> AIMessage:
    return AIMessage(content=text)


class ScriptedLLM:
    def __init__(self, replies: List[Union[AIMessage, Callable]], default: str = "done"):
        self.replies = list(replies)
        self.default = default
        self.seen: List[list] = []
        self.bound_tools: list = []

    def bind_tools(self, tools):
        self.bound_tools = list(tools)
        return self

    def invoke(self, messages, **kw):
        self.seen.append(list(messages))
        if not self.replies:
            return AIMessage(content=self.default)
        r = self.replies.pop(0)
        return r(messages) if callable(r) else r


def user_requests(messages):
    """The user's own words, without the project overview that rides on the first message."""
    return [m.content.split("Request: ", 1)[-1] if m.content.startswith("[Project overview") else m.content
            for m in messages if m.type == "human"]


def first_human(messages) -> str:
    return next(m.content for m in messages if m.type == "human")
