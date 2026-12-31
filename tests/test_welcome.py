"""Welcome screen and table rendering."""
import re
import time
from pathlib import Path

from atun import __version__
from atun.ui.render import table
from atun.ui.welcome import TUNA, greeting, welcome

plain = lambda s: re.sub(r"\033\[[0-9;]*m", "", s)  # noqa: E731


def test_greeting_by_hour():
    day = time.mktime((2026, 11, 25, 9, 0, 0, 0, 0, -1))
    assert greeting(day, "ana") == "Good morning, ana!"
    assert greeting(day + 5 * 3600, "ana").startswith("Good afternoon")
    assert greeting(day + 10 * 3600, "").startswith("Good evening") and greeting(day + 13.5 * 3600, "").startswith("Good night")


def test_table_aligns_and_wraps_the_last_column():
    t = plain(table([("a", "x " * 60), ("bbb", "y")], headers=("k", "v"), max_width=40))
    assert len({len(l) for l in t.splitlines()}) == 1 and max(len(l) for l in t.splitlines()) <= 40
    assert t.splitlines()[0].startswith("┌") and "├" in t and t.splitlines()[-1].startswith("└")


def test_welcome_is_a_tuna_made_of_words_a_greeting_and_one_facts_line_without_tables():
    out = plain(welcome(Path.home() / "proj", "manual", "ollama", "qwen3", tool_count=30, seed=1))
    art = "\n".join(TUNA)
    for word in ("ATUN", "SARDINA", "BOQUERON", "LUBINA"):
        assert word in art
    assert len(TUNA) >= 11 and max(len(l) for l in TUNA) <= 50                 # long, but fits an 80-column terminal
    assert "atun · Good" in out and f"atun {__version__} · 30 tools" in out
    assert "model  qwen3  (ollama)" in out and "mode   manual · ~/proj" in out and "/model" in out and "┌" not in out and "│" not in out



def test_boot_provider_menu_stores_the_key_and_picks_gemini(monkeypatch):
    import os

    from atun.config import get_api_key
    from atun.llm import setup_provider
    from atun.ui import menus
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("ATUN_PROVIDER", "")
    monkeypatch.setattr(menus, "menu", lambda title, opts, default=0: 3)           # "Set or replace the Gemini API key"

    def fake_setup(provider, key=None, ask=None):
        setup_provider.store_key("GEMINI_API_KEY", "AIza" + "y" * 35)
        return 0
    monkeypatch.setattr(setup_provider, "run_setup_provider", fake_setup)
    assert menus.choose_provider({}) == "gemini" and os.environ["ATUN_PROVIDER"] == "gemini"
    assert get_api_key("GEMINI_API_KEY").startswith("AIza")
    monkeypatch.setattr(menus, "menu", lambda title, opts, default=0: 0)
    assert menus.choose_provider({}) == "ollama" and os.environ["ATUN_PROVIDER"] == "ollama"


def test_boot_menu_has_atun_model_and_falls_back_to_local_when_the_server_says_no(monkeypatch, capsys):
    import os

    from atun.llm import setup_provider
    from atun.ui import menus
    monkeypatch.setenv("ATUN_PROVIDER", "")
    monkeypatch.setattr(menus, "menu", lambda title, opts, default=0: 2)           # "Atun model: your own atun server"
    seen = {}
    monkeypatch.setattr(menus, "menu", lambda title, opts, default=0: (seen.setdefault("opts", opts), 2)[1])
    monkeypatch.setattr(setup_provider, "run_setup_atun", lambda *a, **k: 0)
    assert menus.choose_provider({}) == "atun-model" and os.environ["ATUN_PROVIDER"] == "atun-model"
    assert any(o.startswith("Atun model") for o in seen["opts"]) and any("Atun model server address and token" in o for o in seen["opts"])
    monkeypatch.setattr(setup_provider, "run_setup_atun", lambda *a, **k: 1)
    assert menus.choose_provider({}) == "ollama" and os.environ["ATUN_PROVIDER"] == "ollama"       # a refused login never leaves you with a broken model
    assert "not usable" in capsys.readouterr().out


def test_the_atun_model_menu_entry_names_the_model_once_you_have_logged_in(monkeypatch):
    from atun.ui import menus
    assert menus.atun_label({}) == "" and menus.atun_label({"provider": "ollama", "model": "qwen3:14b"}) == ""
    assert menus.atun_label({"provider": "atun-model", "model": "atun-qwen3.8:latest"}) == " (qwen3.8)"
    seen = {}
    monkeypatch.setenv("ATUN_PROVIDER", "")
    monkeypatch.setattr(menus, "menu", lambda title, opts, default=0: (seen.setdefault("opts", opts), 0)[1])
    menus.choose_provider({"provider": "atun-model", "model": "atun-qwen3.8:latest"})
    assert any(o.startswith("Atun model (qwen3.8): your own atun server") for o in seen["opts"]) and not any("MCP" in o for o in seen["opts"])


def test_the_fish_is_filled_with_letters_only_no_gaps_inside_the_body():
    from atun.ui.welcome import _mask, tuna_lines
    mask, lines = _mask(), tuna_lines(color=False)
    filled = 0
    for row, line in zip(mask, lines, strict=True):
        padded = line.ljust(len(row))
        for on, ch in zip(row, padded, strict=True):
            if on:
                filled += 1
                assert ch.isalpha() or ch == "@", f"gap inside the fish: {line!r}"
            else:
                assert ch == " "
    assert filled > 150 and "ATUNSARDINA" in "".join(lines).replace(" ", "")


def test_install_script_is_valid_bash_and_does_not_build_the_project():
    import subprocess
    from pathlib import Path
    script = Path(__file__).resolve().parent.parent / "install.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    text = script.read_text()
    assert "pip install -q -e" not in text and "PYTHONPATH" in text            # no editable build, no setuptools warning


def test_the_logo_is_the_same_tuna_as_an_svg():
    import xml.etree.ElementTree as ET

    from atun.ui.welcome import WORDS, logo_svg
    svg = logo_svg()
    root = ET.fromstring(svg)
    letters = [t.text for t in root.iter("{http://www.w3.org/2000/svg}text") if t.text and len(t.text) == 1]
    assert len(letters) > 150 and "@" in letters and set(letters) <= set(WORDS) | {"@"}      # the fish is made of the same letters
    assert ">atun<" in svg and "local-first coding agent" in svg


def test_welcome_names_the_selected_model_and_the_main_keys_within_80_columns():
    out = plain(welcome(Path.home() / "proj", "auto", "deepseek", "DeepSeek · deepseek-flash", seed=1))
    assert "model  DeepSeek · deepseek-flash" in out
    for key in ("Shift+Tab", "Ctrl+O", "Ctrl+U", "Alt+Enter", "Ctrl+C", "Ctrl+D"):
        assert key in out
    assert max(len(ln) for ln in out.splitlines() if "Ctrl+" in ln or "Shift+" in ln) <= 80
    assert "Ctrl+U" not in plain(welcome(Path.home() / "proj", "auto", "ollama", "qwen3", seed=1))
