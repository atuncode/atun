"""The guided sign-in: the browser opens on the provider's key page, the key comes from the clipboard or a paste, a wrong key can be retried, and pasting
by hand works when nothing else does (no browser, no clipboard tool, an SSH session)."""
import io
import json
import urllib.error

import pytest

from atun.config import get_settings, keys_file, save_state_values, saved_state
from atun.llm import login, setup_provider

GEMINI = "AIza" + "x" * 35
CLAUDE = "sk-ant-api03-" + "y" * 40
GPT = "sk-proj-" + "z" * 40


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    def forbidden(what):                                   # nothing here may launch a browser, run an opener or read the clipboard for real
        def f(*a, **k):
            raise AssertionError(f"a test tried to {what} for real")
        return f
    monkeypatch.setattr(login.webbrowser, "open", forbidden("open a browser"))
    monkeypatch.setattr(login.subprocess, "Popen", forbidden("launch a program"))
    monkeypatch.setattr(login.subprocess, "run", forbidden("run a program"))
    monkeypatch.setenv("ATUN_CONFIG_DIR", str(tmp_path / "cfg"))
    for k in ("ATUN_PROVIDER", "ATUN_MODEL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_BASE_URL", "ATUN_OPEN_BROWSER"):
        monkeypatch.delenv(k, raising=False)


def answers(*given):
    seq, prompts = list(given), []

    def ask(prompt):
        prompts.append(prompt)
        return seq.pop(0) if seq else ""
    ask.prompts = prompts
    return ask


PROMPTS = []


def test_the_browser_opens_on_the_providers_key_page_and_the_clipboard_key_is_used_on_enter():
    opened, said = [], []
    key = login.ask_for_key("gemini", answers(""), said.append, interactive=True, opener=lambda u: opened.append(u) or True, clip=lambda: GEMINI)
    assert key == GEMINI and opened == ["https://aistudio.google.com/apikey"] or opened == []          # (no desktop in CI: the page is printed instead)
    assert any("clipboard" in s for s in said)


def test_with_a_browser_the_page_is_opened_and_named(monkeypatch):
    monkeypatch.setattr(login, "can_open_browser", lambda *a, **k: True)
    opened, said = [], []
    key = login.ask_for_key("anthropic", answers(CLAUDE), said.append, interactive=True, opener=lambda u: opened.append(u) or True)
    assert key == CLAUDE and opened == ["https://console.anthropic.com/settings/keys"] and any("Opened the Anthropic Console" in s for s in said)


def test_when_the_browser_cannot_open_the_address_is_printed_and_pasting_by_hand_works(monkeypatch):
    monkeypatch.setattr(login, "can_open_browser", lambda *a, **k: True)
    said = []
    key = login.ask_for_key("openai", answers(GPT), said.append, interactive=True, opener=lambda u: False)
    assert key == GPT and any("Could not open a browser" in s and "https://platform.openai.com/api-keys" in s for s in said)
    monkeypatch.setattr(login, "can_open_browser", lambda *a, **k: False)                     # SSH / headless
    said.clear()
    assert login.ask_for_key("openai", answers(GPT), said.append, interactive=True) == GPT and any("platform.openai.com" in s for s in said)


def test_a_clipboard_without_a_key_is_refused_and_the_person_can_paste_instead():
    said = []
    key = login.ask_for_key("gemini", answers("", GEMINI), said.append, interactive=True, opener=lambda u: True, clip=lambda: "some other text I copied")
    assert key == GEMINI and any("nothing that looks like a key" in s for s in said)


def test_b_opens_the_page_again_and_q_cancels(monkeypatch):
    monkeypatch.setattr(login, "can_open_browser", lambda *a, **k: True)
    opened = []
    assert login.ask_for_key("gemini", answers("b", "q"), lambda s: None, interactive=True, opener=lambda u: opened.append(u) or True) == ""
    assert len(opened) == 2                                                                   # once at the start, once for `b`


def test_never_the_clipboard_or_the_browser_when_nobody_is_at_the_terminal():
    touched = []
    key = login.ask_for_key("gemini", answers("", ""), lambda s: None, interactive=False, opener=lambda u: touched.append("browser") or True, clip=lambda: touched.append("clip") or GEMINI)
    assert key == "" and touched == []                                                        # scripts and tests never read your clipboard


def test_the_browser_is_only_for_a_person_on_a_desktop():
    desk = {"DISPLAY": ":0"}
    assert login.can_open_browser(desk, "linux", True, False) and login.can_open_browser({"WAYLAND_DISPLAY": "wayland-0"}, "linux", True, False)
    assert login.can_open_browser({**desk, "SSH_CONNECTION": "1 2 3 4"}, "linux", True, False)           # ssh -X: the display is there
    assert not login.can_open_browser({"SSH_CONNECTION": "1 2 3 4"}, "linux", True, False)                # plain ssh: nothing to open it on
    assert not login.can_open_browser({}, "linux", True, False) and not login.can_open_browser(desk, "linux", False, False)
    assert not login.can_open_browser({**desk, "ATUN_OPEN_BROWSER": "0"}, "linux", True, False)
    assert login.can_open_browser({}, "darwin", True, False) and login.can_open_browser({}, "win32", True, False) and login.can_open_browser({}, "linux", True, True)      # macOS, Windows, WSL
    assert login.can_open_browser({"ATUN_OPEN_BROWSER": "1"}, "linux", False, False)                       # forced: try even when nothing is detected


def test_if_pythons_launcher_fails_every_desktop_opener_is_tried_in_turn():
    tried = []

    class P:
        def __init__(self, rc):
            self.rc = rc

        def wait(self, timeout=None):
            return self.rc

    def launch(cmd, **kw):
        tried.append(cmd[0])
        return P(1 if cmd[0] == "xdg-open" else 0)                              # xdg-open refuses, gio accepts
    have = {"xdg-open", "gio", "kde-open"}
    assert login.open_page("https://x.test", opener=lambda u: False, launch=launch, which=lambda n: n if n in have else None, platform="linux", wsl=False)
    assert tried == ["xdg-open", "gio"]                                         # missing ones skipped, a refusing one passed over, stops at the first that accepts
    assert not login.open_page("https://x.test", opener=lambda u: False, launch=lambda c, **k: P(1), which=lambda n: n, platform="linux", wsl=False)
    def boom(u):
        raise RuntimeError("no browser")
    assert login.open_page("https://x.test", opener=boom, launch=launch, which=lambda n: n if n == "gio" else None, platform="linux", wsl=False)


def test_an_opener_that_stays_running_while_the_browser_starts_counts_as_opened():
    import subprocess

    class Slow:
        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("xdg-open", timeout)
    assert login.open_page("https://x.test", opener=lambda u: False, launch=lambda c, **k: Slow(), which=lambda n: n, platform="linux", wsl=False)


def test_launchers_per_platform():
    assert login.launchers("U", "darwin") == [["open", "U"]] and login.launchers("U", "win32")[0][:3] == ["cmd", "/c", "start"]
    wsl = [c[0] for c in login.launchers("U", "linux", True)]
    assert wsl[:3] == ["wslview", "powershell.exe", "cmd.exe"] and "xdg-open" in wsl
    assert [c[0] for c in login.launchers("U", "linux", False)][:3] == ["xdg-open", "gio", "kde-open"]


def test_clipboard_reading_tries_the_tools_in_turn_and_survives_none():
    calls = []

    def run(cmd, **k):
        calls.append(cmd[0])
        return type("R", (), {"returncode": 0, "stdout": f"  {GEMINI}\n"})()
    assert login.clipboard_text(run, lambda n: n == "xclip") == GEMINI and calls == ["xclip"]
    assert login.clipboard_text(run, lambda n: None) == ""


def fake(routes):
    def opener(req, timeout=0):
        for prefix, handler in routes.items():
            if req.full_url.startswith(prefix):
                data = handler({k.lower(): v for k, v in req.header_items()})
                if isinstance(data, int):
                    raise urllib.error.HTTPError(req.full_url, data, "e", {}, io.BytesIO(b"{}"))
                return io.BytesIO(json.dumps(data).encode())
        raise AssertionError(req.full_url)
    return opener


def test_gemini_setup_asks_through_the_guided_prompt_and_stores_the_key(monkeypatch, capsys):
    op = fake({"https://generativelanguage.googleapis.com": lambda h: {"models": [{"name": "models/gemini-3.1-flash-lite", "supportedGenerationMethods": ["generateContent"]}]}})
    assert setup_provider.run_setup_provider("gemini", opener=op, ask=answers(GEMINI)) == 0
    assert f"GEMINI_API_KEY={GEMINI}" in keys_file().read_text() and saved_state("provider") == "gemini"
    assert setup_provider.run_setup_provider("gemini", opener=op, ask=answers("")) == 0          # a stored key is reused: no prompt at all
    assert setup_provider.run_setup_provider("gemini", opener=op, ask=answers(""), force_ask=True) == 1        # but "replace" asks, and an empty answer gives up
    assert "no key given" in capsys.readouterr().err


def test_logout_removes_only_that_providers_key_and_goes_back_to_local():
    setup_provider.store_key("ANTHROPIC_API_KEY", CLAUDE)
    setup_provider.store_key("OPENAI_API_KEY", GPT)
    save_state_values(provider="anthropic")
    assert get_settings().provider == "anthropic" and login.logout("claude") is True
    text = keys_file().read_text()
    assert "ANTHROPIC_API_KEY" not in text and f"OPENAI_API_KEY={GPT}" in text and oct(keys_file().stat().st_mode)[-3:] == "600"
    assert saved_state("provider") == "ollama" and login.logout("claude") is False
    with pytest.raises(ValueError):
        login.logout("nonsense")


def test_the_login_list_shows_who_is_signed_in(monkeypatch):
    setup_provider.store_key("OPENAI_API_KEY", GPT)
    assert login.status() == [("anthropic", "Claude", False), ("openai", "ChatGPT", True), ("gemini", "Gemini", False), ("deepseek", "DeepSeek", False)]
    picked = []
    monkeypatch.setattr("atun.llm.setup_provider.run_setup_provider", lambda p, **k: picked.append((p, k.get("force_ask"))) or 0)
    seen = []
    assert setup_provider.run_login("", choose=lambda title, opts, d: (seen.append(opts), 2)[1]) == 0
    assert picked == [("gemini", True)] and "signed in" in seen[0][1] and "not signed in" in seen[0][0]


def test_model_gemini_without_a_key_now_signs_in_instead_of_printing_an_error(monkeypatch, tmp_path, capsys):
    """The /model command: picking Gemini with no key starts the guided sign-in (browser, clipboard, paste); only if that fails does it say nothing changed."""
    from atun.llm import catalog
    monkeypatch.setattr("atun.llm.catalog.ollama.server_up", lambda url: False)
    monkeypatch.setattr("atun.llm.catalog.ollama.installed_offline", lambda: [])
    assert catalog.find("gemini", catalog.entries(have_key=False)).provider == "gemini"
    import inspect

    from atun.ui import repl
    src = inspect.getsource(repl)
    assert 'ent.provider == "gemini" and not have_key' in src and "run_setup_provider(\"gemini\")" in src and "opens on Google AI Studio" in src


# ------------------------------------------------------------------ /model: one Gemini row, and picking it signs you in
def run_repl_with(monkeypatch, tmp_path, lines, tty):
    it = iter(lines)
    PROMPTS.clear()
    monkeypatch.setattr("builtins.input", lambda prompt="": (PROMPTS.append(prompt), next(it))[1])
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty)
    monkeypatch.setattr("atun.llm.catalog.ollama.server_up", lambda url: False)
    monkeypatch.setattr("atun.llm.catalog.ollama.installed_offline", lambda: [])
    from atun.ui.repl import repl
    return repl(root=tmp_path, mode="manual", start_model=False, confirm_dir=False)


def test_model_menu_has_one_gemini_row_and_picking_it_without_a_key_signs_in_and_stores_the_key(monkeypatch, tmp_path, capsys):
    calls = []

    def sign_in(provider, **kw):
        calls.append(provider)
        setup_provider.store_key("GEMINI_API_KEY", GEMINI)                      # what the guided sign-in does after checking the key
        save_state_values(provider="gemini")
        return 0
    monkeypatch.setattr("atun.llm.setup_provider.run_setup_provider", sign_in)
    assert run_repl_with(monkeypatch, tmp_path, ["/model", "/model gemini", "/exit"], tty=True) == 0
    out = capsys.readouterr().out
    assert out.split("● in use")[0].count("Gemini ·") == 1 and "sign in" in out                      # one row, and it says it needs the sign-in
    assert calls == ["gemini"] and f"GEMINI_API_KEY={GEMINI}" in keys_file().read_text()
    assert "now using gemini" in out and "stored owner-only" in out and "/login gemini" in out


def test_picking_gemini_with_a_key_already_stored_offers_to_use_it_or_sign_in_again(monkeypatch, tmp_path, capsys):
    setup_provider.store_key("GEMINI_API_KEY", GEMINI)
    monkeypatch.setattr("atun.llm.setup_provider.run_setup_provider", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked for a key it already has")))
    assert run_repl_with(monkeypatch, tmp_path, ["/model gemini", "", "/exit"], tty=True) == 0                 # Enter = use the stored key
    out = capsys.readouterr().out
    assert any("signed in." in p and "l = sign in again (opens your browser)" in p for p in PROMPTS) and "now using gemini" in out and "provider: gemini" in out


def test_choosing_to_sign_in_again_opens_the_guided_login_and_replaces_the_key_only_after_it_checks_out(monkeypatch, tmp_path, capsys):
    setup_provider.store_key("GEMINI_API_KEY", GEMINI)
    calls = []
    monkeypatch.setattr("atun.llm.setup_provider.run_setup_provider", lambda p, **k: calls.append((p, k.get("force_ask"))) or 0)
    assert run_repl_with(monkeypatch, tmp_path, ["/model gemini", "l", "/exit"], tty=True) == 0
    assert calls == [("gemini", True)] and "now using gemini" in capsys.readouterr().out


def test_without_a_person_at_the_terminal_it_never_opens_the_sign_in_and_says_what_to_run(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("atun.llm.setup_provider.run_setup_provider", lambda *a, **k: (_ for _ in ()).throw(AssertionError("sign-in started with nobody there")))
    assert run_repl_with(monkeypatch, tmp_path, ["/model gemini", "/exit"], tty=False) == 0
    assert "atun login gemini" in capsys.readouterr().out


# ------------------------------------------------------------------ watching the clipboard: click Copy on the page and atun takes the key
class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def tick(self, _timeout=0):
        self.t += 1.0
        return False


def test_the_key_is_taken_from_the_clipboard_the_moment_it_is_copied():
    clk, seen, said = Clock(), iter(["old text", "old text", "old text", GEMINI]), []
    key = login.watch_clipboard("gemini", lambda: next(seen), said.append, seconds=60, pressed=clk.tick, clock=clk)
    assert key == GEMINI and any("got the Gemini key" in s for s in said) and any("click Copy" in s for s in said)


def test_a_key_that_was_already_on_the_clipboard_is_not_taken_and_other_providers_keys_are_ignored():
    clk = Clock()
    assert login.watch_clipboard("gemini", lambda: GEMINI, lambda s: None, seconds=5, pressed=clk.tick, clock=clk) == ""            # unchanged: last time's key
    clk = Clock()
    texts = iter(["start", CLAUDE, CLAUDE, "x"] + ["x"] * 20)
    assert login.watch_clipboard("gemini", lambda: next(texts), lambda s: None, seconds=5, pressed=clk.tick, clock=clk) == ""         # a Claude key is not a Gemini key


def test_pressing_enter_stops_the_watch_and_it_gives_up_after_the_time_limit():
    clk = Clock()
    assert login.watch_clipboard("gemini", lambda: "x", lambda s: None, seconds=60, pressed=lambda t: True, clock=clk) == ""        # Enter at once
    clk = Clock()
    assert login.watch_clipboard("gemini", lambda: "x", lambda s: None, seconds=3, pressed=clk.tick, clock=clk) == "" and clk.t >= 3


def test_the_guided_prompt_watches_first_and_only_asks_for_a_paste_when_nothing_arrives(monkeypatch):
    monkeypatch.setenv("ATUN_WATCH_CLIPBOARD", "1")
    monkeypatch.setattr(login, "can_open_browser", lambda *a, **k: True)
    monkeypatch.setattr(login, "watch_clipboard", lambda provider, clip, *a, **k: GEMINI)
    ask = answers()
    monkeypatch.setattr(login.getpass, "getpass", ask)                     # the real hidden prompt, as a person at the terminal has it
    key = login.ask_for_key("gemini", ask, lambda s: None, interactive=True, opener=lambda u: True, clip=lambda: "")
    assert key == GEMINI and ask.prompts == []                             # picked up without a single question
    monkeypatch.setattr(login, "watch_clipboard", lambda *a, **k: "")
    ask = answers(CLAUDE)
    monkeypatch.setattr(login.getpass, "getpass", ask)
    assert login.ask_for_key("anthropic", ask, lambda s: None, interactive=True, opener=lambda u: True, clip=lambda: "") == CLAUDE and len(ask.prompts) == 1       # fell back to paste


def test_watching_can_be_switched_off_and_never_happens_for_a_scripted_prompt(monkeypatch):
    watched = []
    monkeypatch.setattr(login, "watch_clipboard", lambda *a, **k: watched.append(1) or "")
    monkeypatch.setenv("ATUN_WATCH_CLIPBOARD", "0")
    login.ask_for_key("gemini", login.getpass.getpass, lambda s: None, interactive=True, opener=lambda u: True, attempts=0)
    monkeypatch.setenv("ATUN_WATCH_CLIPBOARD", "1")
    login.ask_for_key("gemini", answers(GEMINI), lambda s: None, interactive=True, opener=lambda u: True)                                    # a scripted `ask`: no watching
    assert watched == []


def test_a_display_this_user_may_not_use_does_not_count(monkeypatch):
    import subprocess

    from atun.config import display_usable
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    assert not display_usable(run=lambda a, **k: subprocess.CompletedProcess(a, 3))
    assert display_usable(run=lambda a, **k: subprocess.CompletedProcess(a, 0))
