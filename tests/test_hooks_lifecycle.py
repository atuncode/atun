"""UserPromptSubmit, SessionStart and Stop hooks are wired into the agent turn."""
import json

from atun.core.agent import ProjectAgent
from atun.runtime.session import Session
from tests.fakes import ScriptedLLM, first_human, say
from tests.test_hooks import script, session


def agent_with_hooks(root, hooks, replies):
    sess = session(root, hooks, mode="auto")
    return ProjectAgent(sess, llm=ScriptedLLM(replies)), sess


def hook(event, cmd):
    return {event: [{"hooks": [{"type": "command", "command": cmd}]}]}


def test_user_prompt_hook_can_block_the_prompt(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    cmd = script(tmp_path / "b.py", '''
        if "password" in d["prompt"]: print("do not paste secrets", file=sys.stderr); sys.exit(2)
    ''')
    a, _ = agent_with_hooks(root, hook("UserPromptSubmit", cmd), [say("ok")])
    out = a.ask("my password is hunter2")
    assert out == "(blocked by a hook: do not paste secrets)" and a._llm.seen == [] and a.history == []
    assert a.ask("fix the bug") == "ok"


def test_user_prompt_hook_context_is_added_for_the_model(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    cmd = script(tmp_path / "c.py", 'print("current ticket: ATUN-7")')
    a, _ = agent_with_hooks(root, hook("UserPromptSubmit", cmd), [say("ok")])
    a.ask("what is open?")
    human = [m.content for m in a._llm.seen[0] if m.type == "human"][0]
    assert "what is open?" in human and "current ticket: ATUN-7" in human


def test_stop_hook_runs_after_every_turn_with_the_reason(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    marker = tmp_path / "stops.jsonl"
    cmd = script(tmp_path / "s.py", f'open({str(marker)!r}, "a").write(json.dumps(d) + "\\n")')
    a, _ = agent_with_hooks(root, hook("Stop", cmd), [say("one"), say("two")])
    a.ask("a")
    a.ask("b")
    rows = [json.loads(line) for line in marker.read_text().splitlines()]
    assert len(rows) == 2 and rows[0]["hook_event_name"] == "Stop" and rows[0]["stop_reason"] == "done"


def test_session_start_context_reaches_the_system_prompt(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    sess = Session(root=root, mode="auto")
    sess.start_context = "deploys are frozen until Monday"
    a = ProjectAgent(sess, llm=ScriptedLLM([say("ok")]))
    a.ask("hi")
    assert "deploys are frozen until Monday" in first_human(a._llm.seen[0])
