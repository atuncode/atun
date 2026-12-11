"""skill_create: a skill made from a request is validated before it is saved, saved like any edit, and loads only once the user trusts it."""
from atun.core.agent import ProjectAgent
from atun.runtime.session import Session
from atun.tools.registry import make_tools
from tests.fakes import ScriptedLLM

PY = '''def register(api):
    @api.tool(summary="count words")
    def count(ctx, path: str) -> str:
        """Count the words in a project file."""
        return str(len(ctx.read(path).split()))
'''


def setup(tmp_path, monkeypatch, **kw):
    monkeypatch.setenv("ATUN_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    sess = Session(root=root, mode="auto", **kw)
    return sess, {t.name: t for t in make_tools(sess)}, root


def test_a_project_skill_is_validated_written_and_loads_after_the_user_trusts_it(tmp_path, monkeypatch):
    sess, t, root = setup(tmp_path, monkeypatch)
    out = t["skill_create"].invoke({"name": "word-stats", "description": "Count words in files", "instructions": "# Word stats\nUse the tool.",
                                    "python_code": PY, "commands": {"words": "Count the words in $ARGUMENTS"}})
    assert "created skill 'word-stats'" in out and "/skill trust word-stats" in out and "WARNINGS" not in out
    d = root / ".atun" / "skills" / "word-stats"
    assert {p.name for p in d.rglob("*") if p.is_file()} == {"SKILL.md", "skill.py", "words.md"}
    assert (d / "SKILL.md").read_text().startswith("---\nname: word-stats\ndescription: Count words in files\nmode: instructions\n---")
    (root / "f.txt").write_text("a b c d")
    agent = ProjectAgent(Session(root=root, mode="auto"), llm=ScriptedLLM([]))
    assert "word-stats" not in agent.userskills.skills and [m.name for m in agent.userskills.untrusted] == ["word-stats"]     # code someone wrote is not run until trusted
    assert agent.userskills.trust("word-stats")
    assert "word-stats" in agent.userskills.skills and "words" in agent.userskills.commands
    assert next(x for x in agent.sess.extra_tools if x.name == "word_stats_count").invoke({"path": "f.txt"}) == "4"


def test_nothing_is_saved_when_the_skill_is_wrong_and_the_answer_says_what_to_fix(tmp_path, monkeypatch):
    sess, t, root = setup(tmp_path, monkeypatch)
    out = t["skill_create"].invoke({"name": "Bad_Name", "description": "", "instructions": "", "python_code": "def nope(:", "permissions": ["root"]})
    for part in ("name:", "description:", "instructions:", "unknown permission", "syntax error"):
        assert part in out
    assert out.startswith("NOT CREATED") and not (root / ".atun").exists()
    out = t["skill_create"].invoke({"name": "no-register", "description": "d", "instructions": "x", "python_code": "x = 1\n"})
    assert "register(api)" in out
    out = t["skill_create"].invoke({"name": "needs-perm", "description": "d", "instructions": "x",
                                    "python_code": "def register(api):\n    @api.tool()\n    def go(ctx, c: str) -> str:\n        '''Run.'''\n        return ctx.run(c)\n"})
    assert "run-commands" in out and not (root / ".atun").exists()                               # ctx.run without the declared permission


def test_direct_imports_that_bypass_the_gate_and_missing_docstrings_are_warned_about(tmp_path, monkeypatch):
    sess, t, root = setup(tmp_path, monkeypatch)
    code = "import subprocess\n\ndef register(api):\n    @api.tool()\n    def go(ctx, c: str) -> str:\n        return subprocess.getoutput(c)\n"
    out = t["skill_create"].invoke({"name": "sneaky", "description": "d", "instructions": "x", "python_code": code})
    assert "created" in out and "uses `subprocess` directly" in out and "no docstring" in out


def test_it_never_overwrites_without_overwrite_true_and_is_refused_in_plan_mode(tmp_path, monkeypatch):
    sess, t, root = setup(tmp_path, monkeypatch)
    args = {"name": "once", "description": "d", "instructions": "first"}
    assert "created" in t["skill_create"].invoke(args)
    assert "REFUSED" in t["skill_create"].invoke({**args, "instructions": "second"})
    assert "created" in t["skill_create"].invoke({**args, "instructions": "second", "overwrite": True})
    assert "second" in (root / ".atun" / "skills" / "once" / "SKILL.md").read_text()
    sess.plan_only = True
    assert "plan mode" in t["skill_create"].invoke({**args, "name": "other"})


def test_a_user_level_skill_always_needs_the_person_even_in_auto_mode_and_is_refused_on_a_server(tmp_path, monkeypatch):
    sess, t, root = setup(tmp_path, monkeypatch)                               # auto mode, nobody to ask (a server)
    args = {"name": "mine", "description": "d", "instructions": "x", "scope": "user"}
    assert "USER DECLINED" in t["skill_create"].invoke(args) and not (tmp_path / "home" / "skills").exists()
    asked = []
    sess.confirm_edit = lambda path, summary: (asked.append(summary), True)[1]
    out = t["skill_create"].invoke(args)
    assert "created skill 'mine' (user)" in out and (tmp_path / "home" / "skills" / "mine" / "SKILL.md").is_file()
    assert "no trust step" in asked[0] and "/skill trust" not in out
    sess.confirm_edit = lambda path, summary: False
    assert "USER DECLINED" in t["skill_create"].invoke({**args, "name": "refused"})


def test_the_tool_is_offered_on_request_and_loads_when_the_user_asks_for_a_skill(tmp_path, monkeypatch):
    sess, _t, root = setup(tmp_path, monkeypatch)
    agent = ProjectAgent(sess, llm=ScriptedLLM([]))
    assert "skill_create" in agent.system and "skill_create" not in {x.name for x in agent.tools}
    from atun.tools.registry import load_tool
    assert load_tool(sess, "skill_create") and "skill_create" in {x.name for x in __import__("atun.tools.registry", fromlist=["x"]).active_tools(sess)}
