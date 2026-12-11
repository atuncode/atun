"""Skills: one registry, callable by the user (/skill) and by the model (the `skill` tool), in a fresh agent on the same session."""
import json

from langchain_core.messages import AIMessage

from atun.core import skills
from atun.core.agent import ProjectAgent
from atun.runtime.session import Session
from atun.tools.registry import make_tools

SPEC = {"title": "t", "nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}], "edges": [{"from": "a", "to": "b"}]}


class Quiet:
    """A model that just answers; skills that need no model never call it."""

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        return AIMessage(content="ok")


def agent(tmp_path, **kw):
    sess = Session(root=tmp_path, mode="auto", **kw)
    return ProjectAgent(sess, llm=Quiet()), sess


def test_registry_lists_every_skill_with_its_usage():
    text = skills.describe()
    for name in ("product", "fix", "build", "diagrams"):
        assert f"- {name}:" in text and name in skills.names()
    assert "usage: product <idea>" in text


def test_the_skill_tool_exists_for_the_model_and_lists_and_rejects(tmp_path):
    a, sess = agent(tmp_path)
    t = {x.name: x for x in make_tools(sess)}
    assert "skill" in t
    assert "diagrams" in t["skill"].invoke({"name": "list"}) and "unknown skill" in t["skill"].invoke({"name": "magic"})
    assert t["skill"].invoke({"name": "product"}).startswith("no product started here")


def test_a_skill_runs_on_the_same_session_and_a_skill_cannot_start_a_skill(tmp_path):
    a, sess = agent(tmp_path)
    (tmp_path / "docs/diagrams").mkdir(parents=True)
    (tmp_path / "docs/diagrams/flow.json").write_text(json.dumps(SPEC))
    (tmp_path / "docs/diagrams/flow.svg").write_text("<svg/>")
    out = a.run_skill("diagrams")
    assert "flow.svg" in out and "<svg" in (tmp_path / "docs/diagrams/flow.svg").read_text() and "xmlns" in (tmp_path / "docs/diagrams/flow.svg").read_text()
    assert sess.spawn_agent == a._spawn and sess.run_skill == a.run_skill and not sess.in_skill      # the session still belongs to the caller
    sess.in_skill = True
    assert a.run_skill("diagrams") == "error: skills cannot start other skills"
    sess.in_skill = False


def test_plan_mode_blocks_skills_that_change_files(tmp_path):
    a, sess = agent(tmp_path, plan_only=True)
    assert "plan mode" in a.run_skill("product", "a todo api") and a.run_skill("list").startswith("skills")


def test_product_approval_stays_with_the_human(tmp_path):
    a, sess = agent(tmp_path)
    prod = tmp_path / "docs/product"
    prod.mkdir(parents=True)
    (prod / "state.json").write_text(json.dumps({"idea": "x", "phase": "A", "done": ["A"], "approved": []}))
    (prod / "REQUIREMENTS.md").write_text(
        "# R\n\n## Users\n- u\n\n## Goals\n- g\n\n## Scope\n- s\n\n## Non-goals\n- n\n\n## Requirements\n\n"
        + "".join(f"### R{i}: t{i}\nAcceptance criteria:\n- returns 201 in under {i}00 ms\n\n" for i in (1, 2, 3)) + "## Open questions\n- None\n")
    assert "needs the user" in a.run_skill("product", "approve")                       # nobody to ask: the model cannot approve itself
    sess.ask_user = lambda q: "n"
    assert "did not approve" in a.run_skill("product", "approve") and json.loads((prod / "state.json").read_text())["phase"] == "A"
    sess.ask_user = lambda q: "y"
    assert "phase A approved" in a.run_skill("product", "approve") and json.loads((prod / "state.json").read_text())["phase"] == "B"


def test_the_model_can_call_the_skill_tool_in_a_real_turn(tmp_path):
    (tmp_path / "docs/diagrams").mkdir(parents=True)
    (tmp_path / "docs/diagrams/flow.json").write_text(json.dumps(SPEC))
    (tmp_path / "docs/diagrams/flow.svg").write_text("<svg/>")

    class Caller(Quiet):
        replies = [AIMessage(content="", tool_calls=[{"name": "skill", "args": {"name": "diagrams"}, "id": "1"}]), AIMessage(content="Redrawn.")]

        def invoke(self, messages, **kw):
            return self.replies.pop(0) if self.replies else AIMessage(content="done")
    sess = Session(root=tmp_path, mode="auto")
    a = ProjectAgent(sess, llm=Caller())
    assert a.ask("refresh the diagrams") == "Redrawn."
    assert "xmlns" in (tmp_path / "docs/diagrams/flow.svg").read_text()


def test_the_model_is_told_when_to_use_skills_and_when_not_to(tmp_path):
    from atun.core.prompts import SYSTEM
    a, sess = agent(tmp_path)
    desc = next(t.description for t in a.tools if t.name == "skill")
    assert "NEW product" in desc and "NOT for questions, small edits or single bugs" in desc and "failing tests" in desc
    assert "skill('product'" in SYSTEM and "Never use skills for questions, small edits" in SYSTEM
