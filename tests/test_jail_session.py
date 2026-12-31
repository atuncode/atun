"""Permission behaviour for paths outside the project: ask first, do it where the user said when allowed, never relocate."""
import json

import pytest

from atun.config import config_dir
from atun.runtime.session import NO_RELOCATE, Session
from atun.runtime.shell import supported
from atun.security.audit import audit_dir
from atun.tools.registry import make_tools


class Ask:
    """A scripted `confirm_path`: records every question, answers from a list (default: deny)."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, paths, reason, targets):
        self.calls.append((list(paths), reason, list(targets)))
        return self.answers.pop(0) if self.answers else "deny"


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "config").write_text("Host x\n")
    proj = home / "Code" / "proj"
    proj.mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    (other / "notes.txt").write_text("hello from other\n")
    (other / "tool.py").write_text('"""A helper that lives outside the project."""\n\ndef helper():\n    return 1\n')
    monkeypatch.setenv("HOME", str(home))
    return type("W", (), {"home": home, "proj": proj, "other": other})



def tools(sess):
    return {t.name: t for t in make_tools(sess)}


def session(world, ask=None, **kw):
    s = Session(root=world.proj, mode="auto", **kw)
    s.confirm_path = ask
    return s


# ---------------------------------------------------------------- the scenario from the transcript
def test_write_outside_once_creates_the_file_exactly_where_asked_and_asks_once(world):
    ask = Ask("once")
    s = session(world, ask)
    target = world.other / "cleanup_tar.sh"
    out = tools(s)["write_file"].invoke({"path": str(target), "content": "#!/bin/bash\necho hi\n"})
    assert "edited" in out and target.read_text().startswith("#!/bin/bash")
    assert len(ask.calls) == 1                                           # regression: used to ask twice (resolve + apply)
    assert not (world.proj / "cleanup_tar.sh").exists()                  # and it did NOT land in the project folder
    assert str(target) in ask.calls[0][0][0].as_posix() or ask.calls[0][0][0] == target.resolve()


def test_session_answer_covers_the_directory_so_the_follow_up_chmod_does_not_ask(world):
    ask = Ask("session")
    s = session(world, ask)
    target = world.other / "cleanup_tar.sh"
    t = tools(s)
    t["write_file"].invoke({"path": str(target), "content": "#!/bin/bash\n"})
    out = t["run_shell"].invoke({"command": f"chmod +x {target}"})
    assert "[exit 0]" in out and target.stat().st_mode & 0o111
    assert t["read_file"].invoke({"path": str(target)}).startswith("1\t#!/bin/bash")
    assert len(ask.calls) == 1 and ask.calls[0][2] == [world.other.resolve()]      # the prompt said what 'session' covers


def test_declined_leaves_nothing_anywhere_and_tells_the_model_not_to_relocate(world):
    ask = Ask("deny")
    s = session(world, ask)
    target = world.other / "cleanup_tar.sh"
    out = tools(s)["write_file"].invoke({"path": str(target), "content": "x"})
    assert "USER DECLINED" in out and "Do NOT do it somewhere else" in out and NO_RELOCATE.strip() in out
    assert not target.exists() and not (world.proj / "cleanup_tar.sh").exists() and not list(world.proj.iterdir())


def test_nobody_to_ask_is_a_refusal_with_the_same_instruction(world):
    s = session(world, ask=None)
    out = tools(s)["write_file"].invoke({"path": str(world.other / "a.sh"), "content": "x"})
    assert "nobody to ask" in out and "Do NOT do it somewhere else" in out and not (world.other / "a.sh").exists()
    plan = session(world, Ask("session"), plan_only=True)                       # plan mode never prompts: it is read-only
    assert "nobody to ask" in tools(plan)["read_file"].invoke({"path": str(world.other / "notes.txt")})
    assert "plan mode" in tools(plan)["write_file"].invoke({"path": str(world.other / "b.sh"), "content": "x"})


# ---------------------------------------------------------------- a grant never covers more than it should
def test_a_bwrap_session_grant_for_a_file_in_the_home_directory_covers_only_that_file(world, monkeypatch):
    monkeypatch.setenv("ATUN_JAIL", "bwrap")                                  # mounts are per folder, so a grant stays narrow
    ask = Ask("session", "deny")
    s = session(world, ask)
    t = tools(s)
    mine = world.home / "cleanup_tar.sh"
    t["write_file"].invoke({"path": str(mine), "content": "x"})
    assert mine.exists()
    assert set(s.grants) == {str(mine.resolve())}                              # NOT the whole home directory
    assert ask.calls[0][2] == [mine.resolve()]
    out = t["write_file"].invoke({"path": str(world.home / "other.sh"), "content": "y"})
    assert "USER DECLINED" in out and not (world.home / "other.sh").exists()   # a sibling still needs its own answer


def test_credentials_stay_protected_even_inside_a_granted_directory(world):
    ask = Ask("once")
    s = session(world, ask)
    s.grant(world.home, {"read", "write"})                                     # the user explicitly allowed the whole home
    t = tools(s)
    out = t["read_file"].invoke({"path": str(world.home / ".ssh" / "config")})
    assert "protected location" in out and "Host x" not in out and ask.calls == []
    out = t["run_shell"].invoke({"command": f"cat {world.home}/.ssh/config"})
    assert "protected location" in out and "Host x" not in out
    assert "edited" in t["write_file"].invoke({"path": str(world.home / "fine.txt"), "content": "ok"})


def test_granting_a_credentials_directory_is_refused(world):
    s = session(world)
    with pytest.raises(PermissionError):
        s.grant(world.home / ".ssh", {"read"})


def test_an_explicit_allow_rule_is_the_only_way_to_open_credentials(world):
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "settings.json").write_text(json.dumps({"permissions": {"allow": [f"Read({world.home}/.ssh/config)"]}}))
    ask = Ask("once")
    out = tools(session(world, ask))["read_file"].invoke({"path": str(world.home / ".ssh" / "config")})
    assert "Host x" in out and len(ask.calls) == 1                               # the rule lifts the protection; the jail still asks
    (config_dir() / "settings.json").unlink()
    assert "protected location" in tools(session(world, Ask("once")))["read_file"].invoke({"path": str(world.home / ".ssh" / "config")})


# ---------------------------------------------------------------- every tool that can look outside asks first
@pytest.mark.parametrize("tool,args,shows", [
    ("read_file", lambda w: {"path": str(w.other / "notes.txt")}, "hello from other"),
    ("list_dir", lambda w: {"path": str(w.other)}, "notes.txt  ("),
    ("repo_map", lambda w: {"path": str(w.other)}, "A helper that lives outside the project."),   # used to bypass the jail
    ("search", lambda w: {"pattern": "hello", "path": str(w.other)}, "hello from other"),
])
def test_listing_and_reading_tools_ask_before_looking_outside(world, tool, args, shows):
    ask = Ask("once")
    out = tools(session(world, ask))[tool].invoke(args(world))
    assert len(ask.calls) == 1 and shows in out                                   # approved once: the work is done, where asked
    denied = tools(session(world, Ask("deny")))[tool].invoke(args(world))
    assert "USER DECLINED" in denied and shows not in denied                      # declined: none of the content leaks


def test_glob_never_lists_outside_files_without_asking(world):
    (world.proj / "a.py").write_text("x = 1\n")
    (world.proj / "link").symlink_to(world.other)
    out = tools(session(world, Ask()))["glob"].invoke({"pattern": "**/*.txt"})
    assert "notes.txt" not in out                                              # a symlink out of the project is not followed silently


# ---------------------------------------------------------------- the shell
def test_shell_commands_naming_outside_paths_ask_and_run_after_once(world):
    ask = Ask("once")
    s = session(world, ask)
    out = tools(s)["run_shell"].invoke({"command": f"cat {world.other}/notes.txt"})
    assert "hello from other" in out and len(ask.calls) == 1
    out = tools(s)["run_shell"].invoke({"command": f"cat {world.other}/notes.txt"})      # 'once' means once
    assert len(ask.calls) == 1 or "USER DECLINED" in out


def test_shell_declined_does_not_run_and_says_not_to_relocate(world):
    s = session(world, Ask("deny"))
    out = tools(s)["run_shell"].invoke({"command": f"cp {world.proj}/a.txt {world.other}/a.txt"})
    assert "USER DECLINED" in out and "Do NOT do it somewhere else" in out and not (world.other / "a.txt").exists()


@pytest.mark.skipif(not supported(), reason="needs bash")
def test_cd_outside_with_a_session_grant_persists_and_relative_paths_then_work(world):
    ask = Ask("session")
    s = session(world, ask)
    t = tools(s)
    out = t["run_shell"].invoke({"command": f"cd {world.other}"})
    assert f"[cwd: {world.other.resolve()}]" in out and s.cwd == world.other.resolve()
    assert "hello from other" in t["run_shell"].invoke({"command": "cat notes.txt"})
    assert "hello from other" in t["read_file"].invoke({"path": "notes.txt"})           # tools follow the shell's directory
    assert len(ask.calls) == 1
    s.shutdown()


@pytest.mark.skipif(not supported(), reason="needs bash")
def test_cd_outside_with_once_is_undone_so_the_shell_never_lives_outside_the_jail(world):
    s = session(world, Ask("once"))
    out = tools(s)["run_shell"].invoke({"command": f"cd {world.other} && ls"})
    assert "notes.txt" in out and "moved back to the project" in out and s.cwd == world.proj
    s.shutdown()


@pytest.mark.skipif(not supported(), reason="needs bash")
def test_a_dynamic_cd_that_the_scanner_cannot_see_is_still_contained(world):
    s = session(world, Ask())
    tools(s)["run_shell"].invoke({"command": f'cd "$(dirname {world.other}/x)/."'})   # path built at run time
    assert s.cwd == world.proj
    s.shutdown()


@pytest.mark.skipif(not supported(), reason="needs bash")
def test_private_temp_dir_is_reachable_and_cleaned_up_but_shared_tmp_is_not(world):
    ask = Ask()
    s = session(world, ask)
    t = tools(s)
    assert "[exit 0]" in t["run_shell"].invoke({"command": 'echo x > "$TMPDIR/scratch.txt" && cat "$TMPDIR/scratch.txt"'})
    assert ask.calls == []
    tmp = s.tmpdir
    assert tmp.exists()
    out = t["run_shell"].invoke({"command": "touch /tmp/atun-jail-probe"})
    assert "USER DECLINED" in out and len(ask.calls) == 1                         # the shared /tmp asks like any other place
    s.shutdown()
    assert not tmp.exists()


# ---------------------------------------------------------------- policy
def test_policy_can_forbid_leaving_the_project_without_asking(world):
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "settings.json").write_text(json.dumps({"permissions": {"allowOutsideRoot": False}}))
    ask = Ask("session")
    s = session(world, ask)
    out = tools(s)["read_file"].invoke({"path": str(world.other / "notes.txt")})
    assert "policy does not allow leaving it" in out and ask.calls == []


def test_additional_directories_are_pre_granted_by_user_policy_but_need_trust_from_a_project(world):
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "settings.json").write_text(json.dumps({"permissions": {"additionalDirectories": [str(world.other)]}}))
    ask = Ask()
    assert "hello from other" in tools(session(world, ask))["read_file"].invoke({"path": str(world.other / "notes.txt")})
    assert ask.calls == []
    (config_dir() / "settings.json").unlink()
    (world.proj / ".atun").mkdir()
    (world.proj / ".atun" / "settings.json").write_text(json.dumps({"permissions": {"additionalDirectories": [str(world.other)]}}))
    ask2 = Ask("deny")
    s = session(world, ask2)                                                      # a cloned repo cannot widen its own jail
    assert s.policy.pending_trust and "USER DECLINED" in tools(s)["read_file"].invoke({"path": str(world.other / "notes.txt")})
    assert len(ask2.calls) == 1


def test_jail_can_be_switched_off_by_the_user_but_never_below_a_policy_floor(world, monkeypatch):
    monkeypatch.setenv("ATUN_JAIL", "off")
    assert "hello from other" in tools(session(world, Ask()))["read_file"].invoke({"path": str(world.other / "notes.txt")})
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "settings.json").write_text(json.dumps({"permissions": {"jail": "paths"}}))
    ask = Ask("deny")
    s = session(world, ask)
    assert s.jail_mode == "paths" and "USER DECLINED" in tools(s)["read_file"].invoke({"path": str(world.other / "notes.txt")})


# ---------------------------------------------------------------- editing outside, and the audit trail
def test_manual_mode_asks_for_the_path_and_then_for_the_edit(world):
    order = []
    s = Session(root=world.proj, mode="manual")
    s.confirm_path = lambda p, r, t: order.append("path") or "once"
    s.confirm_edit = lambda p, d: order.append("edit") or True
    tools(s)["write_file"].invoke({"path": str(world.other / "n.txt"), "content": "x"})
    assert order == ["path", "edit"] and (world.other / "n.txt").exists()


def test_undo_of_an_edit_outside_the_project_works_without_asking_again(world):
    ask = Ask("once")
    s = session(world, ask)
    (world.other / "n.txt").write_text("old\n")
    tools(s)["write_file"].invoke({"path": str(world.other / "n.txt"), "content": "new\n"})
    assert s.undo().startswith("undone: restored") and (world.other / "n.txt").read_text() == "old\n" and len(ask.calls) == 1


def test_every_decision_is_audited(world):
    s = session(world, Ask("once", "deny", "session"))
    t = tools(s)
    for name in ("a.txt", "b.txt", "c.txt"):
        d = world.other.parent / ("d_" + name)
        d.mkdir()
        t["write_file"].invoke({"path": str(d / name), "content": "x"})
    events = [json.loads(line)["event"] for f in audit_dir().glob("audit-*.jsonl") for line in f.read_text().splitlines()]
    assert {"path.granted", "path.declined"} <= set(events)


@pytest.mark.parametrize("answer", ["session", "always"])
def test_one_answer_covers_every_folder_outside_but_never_credentials(tmp_path, monkeypatch, answer):
    from atun.runtime.session import Session
    for name in ("proj", "a", "b"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".ssh").mkdir(parents=True)
    asked = []
    s = Session(root=tmp_path / "proj")
    s.confirm_path = lambda paths, why, targets=None: asked.append(paths) or answer
    assert s.check_paths([tmp_path / "a" / "x.png"], "read", "r") is None
    assert s.check_paths([tmp_path / "b" / "y.png"], "write", "w") is None
    assert len(asked) == 1
    assert "protected location" in s.check_paths([tmp_path / "home" / ".ssh" / "id_rsa"], "read", "r")
    later = Session(root=tmp_path / "proj")
    later.load_remembered()
    assert later.outside_open is (answer == "always")
