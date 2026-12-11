"""Deferred tools: a small core is offered, the model loads the rest with tool_search, or just calls one by name."""
from langchain_core.messages import AIMessage

from atun.core.agent import ProjectAgent
from atun.runtime.session import Session
from atun.tools.registry import CORE, DEFERRED, active_tools, deferred_index, load_tool, make_tools


def names(tools):
    return {t.name for t in tools}


def test_the_agent_is_offered_a_small_core_plus_tool_search(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    offered = names(active_tools(s))
    assert offered == (set(CORE) - {"skill"}) | {"tool_search"} and "web" not in offered and "git" not in offered     # `skill` needs an agent
    assert (set(DEFERRED) - {"delegate"}) | (set(CORE) - {"skill"}) == names(make_tools(s))                                              # nothing is lost: core + deferred = every tool


def test_tool_search_by_name_and_by_keyword_loads_and_describes(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    t = {x.name: x for x in active_tools(s)}
    out = t["tool_search"].invoke({"query": "web, git"})
    assert out.startswith("loaded") and "- web:" in out and "- git:" in out and s.loaded_tools == {"web", "git"} and s.tools_changed
    out = t["tool_search"].invoke({"query": "download a file"})
    assert "fetch_file" in out and "fetch_file" in s.loaded_tools
    assert "no tool matches" in t["tool_search"].invoke({"query": "teleport"})
    assert {"web", "git", "fetch_file"} <= names(active_tools(s))


def test_load_tool_rejects_unknown_names_and_the_search_tool_goes_when_nothing_is_left(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    assert not load_tool(s, "no_such_tool") and not load_tool(s, "read_file")
    for n in DEFERRED:
        load_tool(s, n)
    assert "tool_search" not in names(active_tools(s))


class Recorder:
    """A scripted model that remembers which tools it was offered each time the loop (re)bound them."""

    def __init__(self, replies):
        self.replies, self.bindings = list(replies), []

    def bind_tools(self, tools):
        self.bindings.append(sorted(t.name for t in tools))
        return self

    def invoke(self, messages, **kw):
        return self.replies.pop(0) if self.replies else AIMessage(content="done")


def test_a_tool_loaded_in_a_step_is_offered_from_the_next_model_call(tmp_path):
    llm = Recorder([AIMessage(content="", tool_calls=[{"name": "tool_search", "args": {"query": "web"}, "id": "1"}]), AIMessage(content="Loaded it.")])
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm)
    assert a.ask("find something online") == "Loaded it."
    assert "web" not in llm.bindings[0] and "web" in llm.bindings[-1] and len(llm.bindings) == 2
    assert "web" in names(a.tools)                                                # and it stays loaded for the rest of the session
    a.ask("again")
    assert "web" in llm.bindings[-1]


def test_calling_a_deferred_tool_by_name_loads_and_runs_it(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    llm = Recorder([AIMessage(content="", tool_calls=[{"name": "git", "args": {"action": "status"}, "id": "1"}]), AIMessage(content="Checked.")])
    sess = Session(root=tmp_path, mode="auto")
    a = ProjectAgent(sess, llm=llm)
    assert a.ask("git status please") == "Checked."
    assert "git" in sess.loaded_tools
    tool_msgs = [m for m in a.history if m.type == "tool"]
    assert tool_msgs and "unknown tool" not in tool_msgs[0].content                # it ran (not a git repo here: git itself answers)


def test_the_index_in_the_system_prompt_lists_every_deferred_tool(tmp_path):
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=Recorder([]))
    for n in DEFERRED:
        assert n in a.system, n
    assert deferred_index() in a.system and "tool_search" in a.system
