"""Planning and collaboration tools: task list, questions to the human, sub-agents."""
import re
from typing import List

from langchain_core.tools import tool

from atun.runtime.session import Session


def render_todos(todos: List[dict]) -> str:
    mark = {"pending": "[ ]", "doing": "[~]", "done": "[x]", "failed": "[!]"}
    return "\n".join(f"{i}. {mark[x['status']]} {x['text']}" for i, x in enumerate(todos, 1))


TODO_ICON = {"pending": "☐", "doing": "◐", "done": "✔", "failed": "✗"}


def todo_view(todos: List[dict]) -> str:
    """The task list for the person: a count and one aligned line per item with its CURRENT status. '' when there is none."""
    if not todos:
        return ""
    done = sum(1 for x in todos if x.get("status") == "done")
    width = len(str(len(todos)))
    rows = [f"  {str(i).rjust(width)}. {TODO_ICON.get(x.get('status', 'pending'), '☐')} {x.get('text', '')}" for i, x in enumerate(todos, 1)]
    return f"Todo list: {done}/{len(todos)} done\n" + "\n".join(rows)


def make_planning_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def ask_user(question: str) -> str:
        """Ask the human a short clarifying question."""
        if sess.ask_user is None:
            return "no user available: state your assumption and continue."
        if sess.mode == "auto" and not sess.policy.locked:
            return "automatic mode: do not ask. Take the sensible default, say which in your final answer, and continue."
        return sess.ask_user(question) or "(no answer)"

    @tool
    @hooked
    def todo_write(tasks: str) -> str:
        """Write the task list as a markdown checklist: '- [ ] todo', '- [~] doing', '- [x] done'."""
        items = []
        for line in tasks.splitlines():
            m = re.match(r"\s*(?:[-*]|\d+[.)])\s*(?:\[([ x~!X])\])?\s*(.+)", line)
            if m:
                mark = (m.group(1) or " ").lower()
                items.append({"text": m.group(2).strip(), "status": {" ": "pending", "~": "doing", "x": "done", "!": "failed"}[mark]})
        if not items:
            return "error: no tasks parsed. Use lines like '- [ ] task'."
        sess.todos[:] = items
        sess.on_event(todo_view(sess.todos))
        return f"{len(items)} tasks recorded"

    @tool
    @hooked
    def todo_read() -> str:
        """Show the task list."""
        return render_todos(sess.todos) or "no tasks"

    @tool
    @hooked
    def delegate(task: str) -> str:
        """Run a read-only research task in a separate sub-agent with a fresh context; returns its findings."""
        if sess.spawn_agent is None:
            return "sub-agents are not available here"
        sess.log("subagent", task=task[:300])
        return sess.spawn_agent(task)

    tools = [todo_write, todo_read, ask_user]
    @tool
    @hooked
    def skill(name: str, arguments: str = "") -> str:
        """Run a workflow in its own context. product: the user wants a NEW product, app or service designed from an idea (requirements, architecture, contracts and tests; each phase checked by code and approved by the user). fix: repair failing tests. build: implement a defined feature from a plan. diagrams: redraw the project's diagrams. NOT for questions, small edits or single bugs. Your own skills listed in the prompt run the same way. skill('list') shows usage; arguments = the idea, a test command or a filter. Never claim the user approved a phase."""
        if sess.run_skill is None:
            return "skills are not available here"
        return sess.run_skill(name, arguments)

    if sess.spawn_agent is not None and not sess.is_child:
        tools.append(delegate)
    if sess.run_skill is not None and not sess.is_child:
        tools.append(skill)
    return tools
