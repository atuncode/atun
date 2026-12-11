"""Remembered choices: folder, mode, provider and model are offered again on the next start."""
import json

from atun.config import config_dir
from atun.ui import menus
from atun.ui import repl as repl_mod


def feed(monkeypatch, answers):
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))


def state():
    return json.loads((config_dir() / "state.json").read_text())


def test_last_directory_shortcut(tmp_path, monkeypatch, capsys):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    feed(monkeypatch, ["l"] + [""])
    assert menus.choose_directory(a, str(b)) == b.resolve()
    assert "last used" in capsys.readouterr().out


def test_choices_are_saved_per_folder_and_offered_next_time(tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    for k in ("ATUN_PROVIDER", "ATUN_MODEL", "ATUN_GEMINI_MODELS"):
        monkeypatch.setenv(k, "x")
        monkeypatch.delenv(k)
    monkeypatch.setattr(menus, "choose_model", lambda st: __import__("os").environ.__setitem__("ATUN_MODEL", "qwen-a"))
    monkeypatch.setattr(repl_mod, "choose_model", menus.choose_model)
    monkeypatch.setattr(repl_mod, "choose_provider", lambda st: "ollama")
    monkeypatch.setattr(repl_mod, "offer_native_variant", lambda st: None)
    monkeypatch.setattr(repl_mod, "ensure_ready", lambda say, ask=None: True)
    monkeypatch.setattr(repl_mod, "start_warmup", lambda agent, say: None)
    monkeypatch.setattr(repl_mod, "choose_directory", lambda start, last=None, confirmed=None: start)
    monkeypatch.setattr(menus, "menu", lambda title, opts, default=0: 2)                         # mode #3 = auto
    monkeypatch.setattr(repl_mod, "menu", menus.menu)
    feed(monkeypatch, ["", "/exit"])                                                             # trust prompt etc. get Enter
    repl_mod.repl(root=proj, confirm_dir=True, start_model=True, llm=None)
    mem = state()["projects"][str(proj.resolve())]
    assert mem["mode"] == "auto" and mem["model"] == "qwen-a" and state()["last_dir"] == str(proj.resolve())

    # second start: remembered settings are offered and accepted with Enter; no mode/model menus are shown
    for k in ("ATUN_PROVIDER", "ATUN_MODEL", "ATUN_GEMINI_MODELS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(repl_mod, "menu", lambda *a, **k: (_ for _ in ()).throw(AssertionError("mode menu shown")))
    monkeypatch.setattr(repl_mod, "choose_model", lambda st: (_ for _ in ()).throw(AssertionError("model menu shown")))
    monkeypatch.setattr(repl_mod, "choose_provider", lambda st: (_ for _ in ()).throw(AssertionError("provider menu shown")))
    feed(monkeypatch, ["", "/exit"])                                                             # only the trust prompt may ask
    capsys.readouterr()
    repl_mod.repl(root=proj, confirm_dir=True, start_model=True, llm=None)
    out = capsys.readouterr().out
    assert "Using last time" in out and "mode auto" in out and "qwen-a" in out


def test_a_confirmed_directory_is_never_asked_about_again(tmp_path, monkeypatch, capsys):
    d = tmp_path / "proj"
    d.mkdir()
    feed(monkeypatch, [""])                                            # the one time: "Use this directory?" Enter
    assert menus.choose_directory(d) == d.resolve()
    assert str(d.resolve()) in state()["confirmed_dirs"]
    monkeypatch.setattr("builtins.input", lambda prompt="": (_ for _ in ()).throw(AssertionError("asked again")))
    assert menus.choose_directory(d, None, state()["confirmed_dirs"]) == d.resolve()
    assert "confirmed before" in capsys.readouterr().out
    from pathlib import Path
    feed(monkeypatch, [""])                                            # home is a broad folder: always asks
    assert menus.choose_directory(Path.home(), None, [str(Path.home())]) == Path.home().resolve()


def test_started_from_home_the_last_project_is_picked_without_asking(tmp_path, monkeypatch, capsys):
    from pathlib import Path
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr("builtins.input", lambda prompt="": (_ for _ in ()).throw(AssertionError("asked")))
    assert menus.choose_directory(Path.home(), str(proj)) == proj.resolve()
    assert "last used" in capsys.readouterr().out
    assert menus.last_dir_ok(str(proj)) and not menus.last_dir_ok(str(tmp_path / "gone")) and not menus.last_dir_ok(None)
