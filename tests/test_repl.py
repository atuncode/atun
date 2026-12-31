"""Drives the real REPL with scripted keyboard input and a scripted model."""
import json
import os
from pathlib import Path

import pytest

from atun.config import managed_dir
from atun.ui.repl import repl
from tests.fakes import ScriptedLLM, call, first_human, say, user_requests


@pytest.fixture
def drive(monkeypatch, capsys):
    def run(root: Path, inputs, llm=None, mode="manual", **kw):
        it = iter(inputs)

        def fake_input(prompt=""):
            try:
                v = next(it)
            except StopIteration:
                raise EOFError from None
            print(prompt + v)                                   # echo, like a terminal
            return v
        monkeypatch.setattr("builtins.input", fake_input)
        kw.setdefault("start_model", False)
        kw.setdefault("confirm_dir", False)
        code = repl(root=root, mode=mode, llm=llm, **kw)
        return code, capsys.readouterr().out
    return run


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    (d / "a.py").write_text("x = 1\n")
    return d


def edit(old="x = 1", new="x = 2"):
    return call("edit_file", path="a.py", old=old, new=new)


def test_help_prompt_label_and_exit(drive, proj):
    code, out = drive(proj, ["/help", "/exit"])
    assert code == 0 and "atun[manual]>" in out and "/compact" in out and "/rewind" in out


def test_eof_exits_cleanly(drive, proj):
    code, _ = drive(proj, [])
    assert code == 0


def test_manual_mode_shows_the_diff_and_applies_on_yes(drive, proj):
    code, out = drive(proj, ["change x", "y", "/exit"], llm=ScriptedLLM([edit(), say("done")]))
    assert "? edit:" in out and "-x = 1" in out and "+x = 2" in out and "done" in out
    assert (proj / "a.py").read_text() == "x = 2\n"


def test_manual_mode_declined_edit_changes_nothing(drive, proj):
    code, out = drive(proj, ["change x", "n", "/exit"], llm=ScriptedLLM([edit(), say("ok, left it")]))
    assert (proj / "a.py").read_text() == "x = 1\n" and "USER DECLINED" in out


def test_all_edits_switches_to_auto_edit_and_stops_asking(drive, proj):
    llm = ScriptedLLM([edit(), say("one"), edit("x = 2", "x = 3"), say("two")])
    code, out = drive(proj, ["first", "a", "second", "/exit"], llm=llm)
    assert out.count("? edit:") == 1 and (proj / "a.py").read_text() == "x = 3\n"
    assert "atun[auto-edit]>" in out


def test_all_edits_cannot_exceed_the_policy_ceiling(drive, proj):
    managed_dir().mkdir(parents=True)
    (managed_dir() / "managed-settings.json").write_text(json.dumps({"permissions": {"maxMode": "manual"}}))
    llm = ScriptedLLM([edit(), say("one"), edit("x = 2", "x = 3"), say("two")])
    code, out = drive(proj, ["first", "a", "second", "y", "/exit"], llm=llm)
    assert out.count("? edit:") == 2 and "atun[auto-edit]>" not in out          # 'a' did not escape the ceiling


def test_mode_command_respects_the_ceiling(drive, proj):
    managed_dir().mkdir(parents=True)
    (managed_dir() / "managed-settings.json").write_text(json.dumps({"permissions": {"maxMode": "auto-edit"}}))
    code, out = drive(proj, ["/mode auto", "/exit"])
    assert "auto is not allowed by policy; using auto-edit" in out and "mode: auto-edit" in out


def test_command_confirmation_and_always(drive, proj):
    llm = ScriptedLLM([call("run_shell", command="touch one.txt"), say("a"),
                       call("run_shell", command="touch two.txt"), say("b")])
    code, out = drive(proj, ["first", "a", "second", "/exit"], llm=llm)       # 'a' = always for `touch one.txt`
    assert (proj / "one.txt").exists() and out.count("? run:") >= 1
    assert "allow?" in out


def test_todo_ps_logs_stop_when_empty(drive, proj):
    code, out = drive(proj, ["/todo", "/ps", "/logs nope", "/stop", "/exit"])
    assert "no tasks" in out and "no background processes" in out and "no such process" in out


def test_rewind_undo_diff_cost_compact_flow(drive, proj):
    llm = ScriptedLLM([edit(), say("changed"), say("SUMMARY: x was set to 2")])
    code, out = drive(proj, ["change x", "y", "/diff", "/rewind", "/cost", "/compact", "/rewind 1", "/exit"], llm=llm)
    assert "a.py" in out                                   # /diff lists the edited file
    assert "1. change x" in out                            # /rewind lists turns
    assert "model calls: 2" in out and "tool calls: 1" in out
    assert "SUMMARY: x was set to 2" in out                # /compact printed the summary
    assert (proj / "a.py").read_text() == "x = 1\n" and "1 edit(s) undone" in out


def test_undo_command(drive, proj):
    llm = ScriptedLLM([edit(), say("changed")])
    code, out = drive(proj, ["change x", "y", "/undo", "/undo", "/exit"], llm=llm)
    assert (proj / "a.py").read_text() == "x = 1\n" and "restored a.py" in out and "nothing to undo" in out


def test_plan_mode_blocks_edits(drive, proj):
    code, out = drive(proj, ["/plan", "change x", "/exit"], llm=ScriptedLLM([edit(), say("I cannot edit in plan mode")]))
    assert "plan mode" in out and (proj / "a.py").read_text() == "x = 1\n" and "atun[plan]>" in out


def test_fix_command_runs_the_loop(drive, proj):
    (proj / "m.py").write_text("def add(a, b):\n    return a - b\n")
    (proj / "test_m.py").write_text("from m import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    llm = ScriptedLLM([call("edit_file", path="m.py", old="a - b", new="a + b"), say("fixed")])
    code, out = drive(proj, ["/fix", "/exit"], llm=llm, mode="auto")
    assert "✔ passing" in out and "return a + b" in (proj / "m.py").read_text()


def test_unknown_and_cd_commands(drive, proj, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    code, out = drive(proj, ["/nonsense", f"/cd {other}", "/cd /definitely/not/here", "/exit"])
    assert "unknown command" in out and f"project root: {other}" in out and "not a directory" in out


def test_sessions_are_saved_and_continue_restores_them(drive, proj):
    drive(proj, ["remember this", "/exit"], llm=ScriptedLLM([say("noted")]))
    code, out = drive(proj, ["/sessions", "/exit"])
    assert "remember this" in out
    llm = ScriptedLLM([say("I remember")])
    code, out = drive(proj, ["what did I say?", "/exit"], llm=llm, continue_last=True)
    assert "resumed: remember this" in out
    assert user_requests(llm.seen[0]) == ["remember this", "what did I say?"]


def test_continue_with_nothing_saved_starts_fresh(drive, proj):
    code, out = drive(proj, ["/exit"], continue_last=True)
    assert "no saved session" in out


# ------------------------------------------------------------------ trust for a project's own rules and hooks
def write_project_settings(proj, marker: Path):
    hook = f'{os.sys.executable} -c "print(\'ticket ATUN-7 is open\')"'
    (proj / ".atun").mkdir()
    (proj / ".atun" / "settings.json").write_text(json.dumps({
        "permissions": {"allow": ["Bash(touch:*)"]},
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": hook}]}]}}))


def test_startup_offers_trust_and_enables_the_rules_when_accepted(drive, proj, tmp_path):
    write_project_settings(proj, tmp_path / "m")
    llm = ScriptedLLM([call("run_shell", command="touch made.txt"), say("done")])
    # Enter = accept directory, y = trust the project's settings
    code, out = drive(proj, ["", "y", "make a file", "/exit"], llm=llm, confirm_dir=True)
    assert "allow rule : Bash(touch:*)" in out and "hook (SessionStart" in out and "trusted" in out
    assert (proj / "made.txt").exists() and "? run:" not in out           # the project's allow rule skipped the prompt
    assert "ticket ATUN-7 is open" in first_human(llm.seen[0])              # SessionStart hook context reached the model


def test_untrusted_project_rules_stay_off(drive, proj, tmp_path):
    write_project_settings(proj, tmp_path / "m")
    llm = ScriptedLLM([call("run_shell", command="touch made.txt"), say("done")])
    code, out = drive(proj, ["", "n", "make a file", "n", "/exit"], llm=llm, confirm_dir=True)
    assert "not trusted" in out and "? run:" in out and not (proj / "made.txt").exists()
    assert "ATUN-7" not in first_human(llm.seen[0])


def test_cd_reloads_policy_and_offers_trust(drive, proj, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    write_project_settings(other, tmp_path / "m")
    code, out = drive(proj, ["", f"/cd {other}", "y", "/exit"], confirm_dir=True)
    assert "Trust them for this project?" in out and "project root:" in out


def test_warmup_runs_in_the_background_and_never_raises(tmp_path, monkeypatch):
    from atun.core.agent import ProjectAgent
    from atun.runtime.session import Session
    from atun.ui.repl import start_warmup
    monkeypatch.setenv("ATUN_WARM", "true")
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=ScriptedLLM([say("OK")]))
    said = []
    t = start_warmup(a, said.append)
    t.join(5)
    assert not t.is_alive() and said and "warmed up" in said[0] and a.history == []

    class Down(ScriptedLLM):
        def invoke(self, messages):
            raise ConnectionError("ollama is not running")
    b = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=Down([]))
    said2 = []
    start_warmup(b, said2.append).join(5)
    assert said2 == ["(warm-up skipped: ConnectionError)"]


def test_warmup_can_be_disabled(tmp_path, monkeypatch):
    from atun.core.agent import ProjectAgent
    from atun.runtime.session import Session
    from atun.ui.repl import start_warmup
    monkeypatch.setenv("ATUN_WARM", "false")
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=ScriptedLLM([]))
    assert start_warmup(a, print) is None and a._llm.seen == []


# ---------------------------------------------------------------- the transcript scenario: a script requested OUTSIDE the project
@pytest.fixture
def outside(tmp_path):
    d = tmp_path / "elsewhere"
    d.mkdir()
    return d


def test_script_requested_in_another_directory_asks_then_creates_it_there(drive, proj, outside):
    target = outside / "cleanup_tar.sh"
    llm = ScriptedLLM([call("write_file", path=str(target), content="#!/bin/bash\nfind /tmp -name '*.tar.gz' -delete\n"),
                       call("run_shell", command=f"chmod +x {target}"), say("Created and made executable.")])
    code, out = drive(proj, ["create a cleanup script in the other folder", "s", "/exit"], llm=llm, mode="auto")
    assert target.exists() and target.stat().st_mode & 0o111                  # created exactly where asked, and executable
    assert not (proj / "cleanup_tar.sh").exists()                             # never relocated into the project
    assert out.count("? outside the project jail") == 1                       # one question for the whole job
    assert "s and a cover every folder outside the project" in out and "Created and made executable." in out


def test_declining_leaves_no_file_anywhere_and_the_model_is_told_not_to_relocate(drive, proj, outside):
    target = outside / "cleanup_tar.sh"
    llm = ScriptedLLM([call("write_file", path=str(target), content="x"), say("Understood, I did not create it.")])
    code, out = drive(proj, ["create a cleanup script in the other folder", "n", "/exit"], llm=llm, mode="auto")
    assert not target.exists() and not list(proj.glob("*.sh"))
    tool_result = next(m.content for m in llm.seen[1] if m.type == "tool")
    assert "USER DECLINED" in tool_result and "Do NOT do it somewhere else" in tool_result


def test_dirs_allow_revoke_and_jail_commands(drive, proj, outside):
    code, out = drive(proj, ["/dirs", f"/allow {outside}", f"/allow {outside} rw", "/dirs", f"/revoke {outside}", "/dirs",
                             "/allow /definitely/missing", "/exit"])
    assert f"project (jail root): {proj}" in out and "jail level         : paths" in out
    assert "is now reachable (read-only)" in out and "is now reachable (read+write)" in out
    assert f"granted            : {outside.resolve()}  (read+write)" in out
    assert "revoked" in out and out.count("granted            :") == 1          # revoked: gone from the last /dirs
    assert "usage: /allow" in out


def test_allow_refuses_credentials(drive, proj, tmp_path, monkeypatch):
    home = tmp_path / "h"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    code, out = drive(proj, [f"/allow {home}/.ssh", "/exit"])
    assert "protected location" in out


def test_add_dir_flag_pre_approves_a_directory(drive, proj, outside):
    (outside / "n.txt").write_text("preapproved content")
    llm = ScriptedLLM([call("read_file", path=str(outside / "n.txt")), say("read it")])
    code, out = drive(proj, ["read the file", "/exit"], llm=llm, mode="auto", add_dirs=[str(outside)])
    assert "? outside the project jail" not in out and "preapproved content" in next(
        m.content for m in llm.seen[1] if m.type == "tool")
