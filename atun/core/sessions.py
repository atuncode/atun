"""Saved sessions: the conversation, task list and usage, so `atun -c` / `-r` can continue where you left off.

Files live in <state dir>/sessions/<id>.json with owner-only permissions (they can contain code and command output).
The undo stack is NOT persisted: /rewind works within a running session."""
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional

from langchain_core.messages import messages_from_dict, messages_to_dict

from atun.config import state_dir

VERSION = 1


def sessions_dir() -> Path:
    return state_dir() / "sessions"


@dataclass
class SessionMeta:
    id: str
    root: str
    title: str
    updated: float
    turns: int
    model: str

    def label(self) -> str:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.updated))
        return f"{when}  {self.turns:>2} turns  {self.title or '(untitled)'}"


def save_session(agent: Any, in_progress: bool = False, history: Optional[List[Any]] = None) -> Optional[Path]:
    """Write the agent's conversation. Never raises: failing to save must not break the user's work.
    `in_progress` marks a turn that has not finished (a checkpoint): if the process dies, the next start knows it can be continued."""
    msgs = history if history is not None else agent.history
    try:
        d = sessions_dir()
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{agent.session_id}.json"
        data = {"version": VERSION, "id": agent.session_id, "root": str(agent.sess.root), "title": agent.title,
                "created": agent.created, "updated": time.time(), "model": os.getenv("ATUN_MODEL", ""),
                "turns": sum(1 for m in msgs if m.type == "human"), "usage": agent.usage, "in_progress": in_progress,
                "last_stop": getattr(agent, "last_stop", ""), "owner": getattr(agent, "owner", ""),       # owner: the API caller of a network session
                "todos": agent.sess.todos, "artifacts": agent.sess.artifacts, "messages": messages_to_dict(msgs)}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        if os.name == "posix":
            tmp.chmod(0o600)
        tmp.replace(path)
        return path
    except (OSError, TypeError, ValueError):
        return None


def list_sessions(root: Optional[Path] = None) -> List[SessionMeta]:
    out = []
    for f in sessions_dir().glob("*.json"):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if d.get("version") != VERSION:                 # written by another version: not loadable, so not listed
            continue
        if root is not None and d.get("root") != str(root):
            continue
        out.append(SessionMeta(d.get("id", f.stem), d.get("root", ""), d.get("title", ""), d.get("updated", 0),
                               d.get("turns", 0), d.get("model", "")))
    return sorted(out, key=lambda m: m.updated, reverse=True)


def load_session(session_id: str) -> dict:
    data = json.loads((sessions_dir() / f"{session_id}.json").read_text())
    if data.get("version") != VERSION:
        raise ValueError(f"unsupported session version {data.get('version')}")
    return data


def restore_session(agent: Any, data: dict) -> None:
    agent.history = messages_from_dict(data["messages"])
    agent.session_id = data["id"]
    agent.title = data.get("title", "")
    agent.last_stop = "crashed" if data.get("in_progress") else str(data.get("last_stop") or "")      # a turn that never finished can be continued
    agent.created = data.get("created", agent.created)
    agent.sess.todos[:] = data.get("todos", [])
    agent.sess.artifacts.clear()
    agent.sess.artifacts.update({k: dict(v) for k, v in (data.get("artifacts") or {}).items() if isinstance(v, dict)})
    for k, v in (data.get("usage") or {}).items():
        if k in agent.usage:
            agent.usage[k] = int(v)
