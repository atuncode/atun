"""Skill folders: ~/.atun/skills, <repo>/skills and <repo>/.atun/skills; manifest, trust, tools with ctx, hot reload, commands."""
import json
import os
import time
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from atun.config import atun_home
from atun.core.agent import ProjectAgent
from atun.runtime.session import Session
from atun.skill import PERMISSIONS, load_manifest, parse_frontmatter, scaffold

SKILL = """---
name: {name}
description: {desc}
{extra}---
# {name}
Do the thing carefully. Arguments come after the name.
"""


def make(base: Path, name: str, desc: str = "does a thing", extra: str = "", py: str = "", commands: dict = None) -> Path:
    d = base / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(SKILL.format(name=name, desc=desc, extra=extra))
    if py:
        (d / "skill.py").write_text(py)
    for cmd, body in (commands or {}).items():
        (d / "commands").mkdir(exist_ok=True)
        (d / "commands" / f"{cmd}.md").write_text(body)
    return d


class Quiet:
    def __init__(self, replies=()):
        self.replies = list(replies)
        self.bound = []

    def bind_tools(self, tools):
        self.bound.append(sorted(t.name for t in tools))
        return self

    def invoke(self, messages, **kw):
        return self.replies.pop(0) if self.replies else AIMessage(content="done")


def agent(root, llm=None):
    return ProjectAgent(Session(root=root, mode="auto"), llm=llm or Quiet())


# ------------------------------------------------------------------ manifest
def test_frontmatter_subset_and_manifest_validation(tmp_path):
    data, body = parse_frontmatter("---\nname: x\nlist: [a, b]\nflag: true\nperms:\n  - one\n  - two\n---\nBody here\n")
    assert data == {"name": "x", "list": ["a", "b"], "flag": True, "perms": ["one", "two"]} and body == "Body here\n"
    ok = load_manifest(make(tmp_path, "good-one", "fine", "permissions: [network]\n"), "user")
    assert ok.ok and ok.permissions == ["network"] and ok.mode == "instructions" and not ok.mutates and "network" in PERMISSIONS
    cases = {"Bad_Name": "lowercase letters", "no-desc": "needs a one-line `description:`"}
    d = make(tmp_path, "Bad_Name")
    assert any(cases["Bad_Name"] in e for e in load_manifest(d, "user").errors)
    d2 = tmp_path / "no-desc"
    d2.mkdir()
    (d2 / "SKILL.md").write_text("---\nname: no-desc\n---\nbody\n")
    assert any(cases["no-desc"] in e for e in load_manifest(d2, "user").errors)
    assert any("must match the folder" in e for e in load_manifest(make(tmp_path / "x", "real", "d").rename(tmp_path / "x" / "other"), "user").errors)
    m = load_manifest(make(tmp_path, "perm-bad", "d", "permissions: [root]\nmode: weird\nrequires: [definitely_not_installed_pkg]\n"), "user")
    assert len(m.errors) == 3 and any("pip install" in e for e in m.errors)


# ------------------------------------------------------------------ discovery, precedence, trust
def test_three_places_are_scanned_and_trust_applies_to_repo_skills_only(tmp_path):
    root = tmp_path / "proj"
    make(atun_home() / "skills", "mine", "a user skill")
    make(root / "skills", "shared", "committed with the repo")
    make(root / ".atun" / "skills", "private", "local to this project")
    (root / "skills" / "not-a-skill").mkdir()                                            # no SKILL.md: ignored
    (root / "skills" / "not-a-skill" / "README.md").write_text("hi")
    a = agent(root)
    assert set(a.userskills.skills) == {"mine"}                                          # only the user's own skill is trusted by default
    assert {m.name for m in a.userskills.untrusted} == {"shared", "private"}
    listing = a.run_skill("list")
    assert "mine [user]" in listing and "shared [repo]: NOT LOADED, needs your trust" in listing and "private [project]" in listing
    assert a.userskills.trust("shared") and "shared" in a.userskills.skills and "private" not in a.userskills.skills
    assert not a.userskills.trust("nope")
    b = agent(root)                                                                       # the trust record persists
    assert "shared" in b.userskills.skills and {m.name for m in b.userskills.untrusted} == {"private"}
    (root / "skills" / "shared" / "SKILL.md").write_text((root / "skills" / "shared" / "SKILL.md").read_text() + "\nchanged\n")
    assert {m.name for m in agent(root).userskills.untrusted} == {"shared", "private"}   # any change to its content asks again


def test_a_project_skill_overrides_a_repo_skill_which_overrides_a_user_skill(tmp_path):
    root = tmp_path / "proj"
    make(atun_home() / "skills", "dup", "from the user home")
    a = agent(root)
    assert a.userskills.skills["dup"].description == "from the user home"
    make(root / "skills", "dup", "from the repo")
    a2 = agent(root)
    a2.userskills.trust("dup")
    assert a2.userskills.skills["dup"].description == "from the repo"


# ------------------------------------------------------------------ running a skill
def test_instructions_skill_returns_its_instructions_and_the_model_sees_the_index(tmp_path):
    root = tmp_path / "proj"
    make(atun_home() / "skills", "release-notes", "write release notes from the git log")
    (atun_home() / "skills" / "release-notes" / "template.md").write_text("# Release")
    a = agent(root)
    out = a.run_skill("release-notes", "v1.2")
    assert out.startswith("[skill release-notes] Follow these instructions") and "Arguments: v1.2" in out and "Do the thing carefully" in out and "template.md" in out
    assert "release-notes (write release notes from the git log)" in a.system and "Your own skills" in a.system
    assert "release-notes" in a.run_skill("list")


def test_agent_mode_skill_runs_in_a_fresh_agent_and_plan_mode_blocks_it(tmp_path):
    root = tmp_path / "proj"
    make(atun_home() / "skills", "auditor", "audit things", "mode: agent\n")
    llm = Quiet([AIMessage(content="Audit complete: 0 findings.")])
    a = agent(root, llm)
    assert a.run_skill("auditor", "the repo") == "Audit complete: 0 findings."
    a.sess.plan_only = True
    assert "plan mode" in a.run_skill("auditor", "x")


# ------------------------------------------------------------------ python tools
PY = '''
def register(api):
    @api.tool(summary="count the words in a file")
    def count(ctx, path: str, minimum: int = 0) -> str:
        """Count words in a project file. Words shorter than `minimum` characters are ignored."""
        return str(len([w for w in ctx.read(path).split() if len(w) >= minimum]))

    @api.tool(name="shout")
    def shout(ctx, text: str) -> str:
        """Run a shell command (needs the run-commands permission)."""
        return ctx.run("echo " + text)

    @api.tool()
    def boom() -> str:
        """Always fails."""
        raise RuntimeError("kaboom")
'''


def test_python_tools_are_deferred_have_a_hidden_ctx_and_respect_declared_permissions(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("alpha be gamma delta")
    make(atun_home() / "skills", "word-stats", "word statistics", py=PY)
    a = agent(root)
    assert "word_stats_count" in a.sess.extra_deferred and "word_stats_count" not in {t.name for t in a.tools}      # deferred like any other tool
    assert "word_stats_count (count the words in a file [skill word-stats])" in a.system
    from atun.tools.registry import load_tool, make_tools
    for n in ("word_stats_count", "word_stats_shout", "word_stats_boom"):
        assert load_tool(a.sess, n)
    tools = {t.name: t for t in make_tools(a.sess)}
    assert set(tools["word_stats_count"].args) == {"path", "minimum"}                                              # ctx is hidden from the model
    assert tools["word_stats_count"].invoke({"path": "a.txt", "minimum": 4}) == "3"
    assert "DENIED" in tools["word_stats_shout"].invoke({"text": "hi"}) and "run-commands" in tools["word_stats_shout"].invoke({"text": "hi"})
    assert tools["word_stats_boom"].invoke({}).startswith("error: RuntimeError: kaboom")
    assert "Count words in a project file" in tools["word_stats_count"].description


def test_a_declared_permission_unlocks_the_ctx_helper_through_the_normal_gate(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    make(atun_home() / "skills", "runner", "runs things", "permissions: [run-commands]\n", PY)
    a = agent(root)
    from atun.tools.registry import load_tool, make_tools
    load_tool(a.sess, "runner_shout")
    assert "hello" in {t.name: t for t in make_tools(a.sess)}["runner_shout"].invoke({"text": "hello"})


def test_a_broken_skill_is_contained_and_reported(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    make(atun_home() / "skills", "crashy", "raises on import", py="raise RuntimeError('bad import')\n")
    make(atun_home() / "skills", "no-register", "forgot register", py="x = 1\n")
    make(atun_home() / "skills", "clash", "clashes", py="def register(api):\n    @api.tool(name='x')\n    def x() -> str:\n        return ''\n")
    a = agent(root)
    assert "crashy" in a.userskills.skills and "RuntimeError: bad import" in a.userskills.errors["crashy"]
    assert "must define `def register(api):`" in a.userskills.errors["no-register"]
    listing = a.run_skill("list")
    assert "python problem, tools not loaded" in listing and "crashy" in listing and "clash" in a.userskills.skills


# ------------------------------------------------------------------ commands
def test_markdown_commands_become_slash_commands(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    make(atun_home() / "skills", "greeter", "greets", commands={"hello": "---\ndescription: say hi\n---\nGreet the user. Extra: $ARGUMENTS\n", "empty": "---\n---\n"})
    a = agent(root)
    assert set(a.userskills.commands) == {"hello"}
    skill, desc, template = a.userskills.commands["hello"]
    assert (skill, desc) == ("greeter", "say hi") and template.replace("$ARGUMENTS", "warmly").strip() == "Greet the user. Extra: warmly"
    from atun.ui.paste import is_command
    assert is_command("/hello there", frozenset(a.userskills.commands)) and not is_command("/hello there")


# ------------------------------------------------------------------ hot reload
def test_changes_are_picked_up_at_the_next_turn_without_a_restart(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    a = agent(root)
    assert not a.userskills.skills
    make(atun_home() / "skills", "late", "added while running")
    time.sleep(0.01)
    a.ask("hello")
    assert "late" in a.userskills.skills and "late (added while running)" in a.system
    skill_md = atun_home() / "skills" / "late" / "SKILL.md"
    skill_md.write_text(skill_md.read_text().replace("added while running", "edited while running"))
    os.utime(skill_md, (time.time() + 5, time.time() + 5))
    a.ask("again")
    assert a.userskills.skills["late"].description == "edited while running"


# ------------------------------------------------------------------ the model uses a skill in a real turn
def test_the_model_calls_a_user_skill_and_a_skill_tool_in_one_conversation(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("one two three")
    make(atun_home() / "skills", "counter", "count words", py=PY)
    llm = Quiet([AIMessage(content="", tool_calls=[{"name": "skill", "args": {"name": "counter", "arguments": "a.txt"}, "id": "1"}]),
                 AIMessage(content="", tool_calls=[{"name": "counter_count", "args": {"path": "a.txt"}, "id": "2"}]),    # deferred tool called by name: auto-loaded
                 AIMessage(content="It has 3 words.")])
    a = agent(root, llm)
    assert a.ask("how many words in a.txt?") == "It has 3 words."
    tool_texts = [m.content for m in a.history if m.type == "tool"]
    assert tool_texts[0].startswith("[skill counter] Follow these instructions") and tool_texts[1] == "3"


# ------------------------------------------------------------------ scaffold
def test_scaffold_creates_a_working_skill_that_loads_cleanly(tmp_path):
    made = scaffold(atun_home() / "skills" / "my-skill", "my-skill")
    assert {p.name for p in made} == {"SKILL.md", "skill.py", "hello.md"}
    root = tmp_path / "proj"
    root.mkdir()
    (root / "f.txt").write_text("a b c")
    a = agent(root)
    assert "my-skill" in a.userskills.skills and "hello" in a.userskills.commands and not a.userskills.errors
    from atun.tools.registry import load_tool, make_tools
    load_tool(a.sess, "my_skill_word_count")
    assert {t.name: t for t in make_tools(a.sess)}["my_skill_word_count"].invoke({"path": "f.txt"}) == "3"
    with pytest.raises(FileExistsError):
        scaffold(atun_home() / "skills" / "my-skill", "my-skill")
    with pytest.raises(ValueError):
        scaffold(tmp_path / "x", "Bad Name")


def test_trust_record_is_a_plain_json_file_under_the_atun_home(tmp_path):
    root = tmp_path / "proj"
    make(root / "skills", "shared", "x")
    a = agent(root)
    a.userskills.trust("shared")
    data = json.loads((atun_home() / "trust.json").read_text())
    assert len(data) == 1 and list(data)[0].endswith("|repo|shared")
