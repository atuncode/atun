"""Startup menus and remembered choices: directory, model, permission mode."""
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Optional

from atun.config import config_dir, get_settings
from atun.llm.ollama import (
    create_native_variant,
    find_native_variant,
    has_native_tools,
    list_models,
    pull_model,
    server_up,
    start_server,
)
from atun.ui.render import cyan, dim, green, red, yellow

MODES = ("manual", "auto-edit", "auto")
CYCLE = ("manual", "auto-edit", "auto", "plan")             # what the mode key steps through (plan is the read-only state)
MODE_HELP = {
    "plan": "read-only: explore and propose, change nothing",
    "manual": "asks before every edit and every non-read-only command",
    "auto-edit": "edits apply automatically; risky commands still ask",
    "auto": "edits + local commands run without asking; cloud changes, secrets and destructive commands still ask",
}
_MARKERS = (".git", "pyproject.toml", "package.json", "go.mod", "Cargo.toml", "Makefile", "pom.xml", "CMakeLists.txt",
            "setup.py", "requirements.txt", "Gemfile", "composer.json", "main.tf")
def _state_path() -> Path:
    return config_dir() / "state.json"


def load_state() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except Exception:
        return {}


def save_state(**kv) -> None:
    try:
        _state_path().parent.mkdir(parents=True, exist_ok=True)
        _state_path().write_text(json.dumps({**load_state(), **kv}, indent=2))
    except OSError:
        pass


def menu(title: str, options: list, default: int = 0) -> int:
    """Numbered menu; Enter = default. Returns the chosen index (default on EOF)."""
    print(f"\n{cyan(title)}")
    for i, o in enumerate(options, 1):
        print(f"  {i}) {o}" + (dim("   (default)") if i - 1 == default else ""))
    while True:
        try:
            a = input(f"  choose [1-{len(options)}, Enter={default + 1}] ").strip()
        except (EOFError, KeyboardInterrupt):
            return default
        if a == "":
            return default
        if a.isdigit() and 1 <= int(a) <= len(options):
            return int(a) - 1
        print(red("  invalid choice"))


def choose_model(state: dict) -> None:
    """Pick among installed Ollama models (or pull a new one); sets ATUN_MODEL for this run."""
    s = get_settings()
    url = s.ollama_url
    if not server_up(url) and not start_server(url, lambda m: print(dim(f"  {m}"))):
        return
    try:
        models = list_models(url)
    except Exception:
        return
    names = [n for n, _ in models]
    labels = [f"{n}  {dim(f'{sz / 1e9:.1f} GB')}" for n, sz in models] + ["pull another model..."]
    want = os.getenv("ATUN_MODEL") or state.get("model") or s.model
    default = names.index(want) if want in names else 0
    while True:
        i = menu("Model", labels, default)
        if i < len(names):
            os.environ["ATUN_MODEL"] = names[i]
            save_state(model=names[i])
            return
        try:
            new = input("  model to pull (e.g. qwen3:14b, qwen3-coder:30b): ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if new and pull_model(new):
            os.environ["ATUN_MODEL"] = new
            save_state(model=new)
            return
        print(red("  pull failed or cancelled"))


def offer_native_variant(state: dict) -> None:
    """Qwen3-Coder imported from Hugging Face prints tool calls as text; a derived model fixes that."""
    s = get_settings()
    try:
        if not server_up(s.ollama_url) or has_native_tools(s.ollama_url, s.model) or find_native_variant(s.ollama_url, s.model):
            return
        print(yellow(f"\n{s.model} prints tool calls as text with its default template (atun can recover, but it is less reliable)."))
        print(dim("  A derived model reuses the same weights (no download) and uses the dedicated tool-call format."))
        if input("  Create it now? [Y/n] ").strip().lower() in ("n", "no"):
            return
    except (EOFError, KeyboardInterrupt):
        return
    name = create_native_variant(s.model, lambda m: print(dim(f"  {m}")))
    if name:
        os.environ["ATUN_MODEL"] = name
        save_state(model=name)
        print(green(f"  now using {name}"))


def last_dir_ok(last: Optional[str]) -> bool:
    return bool(last) and Path(str(last)).is_dir()


def choose_directory(start: Path, last: Optional[str] = None, confirmed: Optional[list] = None) -> Optional[Path]:
    """Ask the user to confirm the working directory (or type another; `l` = the one used last time). None = quit.
    A folder that was confirmed once is not asked about again (the answer is remembered in state.json); home and `/` always ask."""
    cur = start.resolve()
    broad = cur == Path.home() or cur == Path(cur.anchor)
    if broad and last and last_dir_ok(last):                       # started from home or `/`: the last project is the default, pick it
        print(f"\n{cyan('Working directory:')} {last} {dim('(last used; /cd to change)')}")
        return Path(last).resolve()
    if cur != Path.home() and cur != Path(cur.anchor) and str(cur) in (confirmed or []):
        print(f"\n{cyan('Working directory:')} {cur} {dim('(confirmed before; /cd to change)')}")
        return cur
    last_dir = Path(last) if last and Path(last).is_dir() and Path(last).resolve() != cur else None
    while True:
        print(f"\n{cyan('Working directory:')} {cur}")
        if cur == Path.home() or cur == Path(cur.anchor):
            print(yellow("  warning: this is a very broad folder (home/root); the agent can read everything under it"))
        elif not any((cur / m).exists() for m in _MARKERS):
            print(dim("  (no project files detected here: .git, pyproject.toml, package.json, ...)"))
        print(dim("  atun can read files here, edit them, and run commands (it asks before risky ones)."))
        if last_dir:
            print(dim(f"  last used: {last_dir}   (type l to use it)"))
        try:
            a = input("  Use this directory? [Enter/y = yes · type a path to switch · q = quit] ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return cur if sys.stdin.isatty() is False else None
        if a == "" or a.lower() in ("y", "yes"):
            _remember_confirmed(cur)
            return cur
        if a.lower() == "l" and last_dir:
            cur = last_dir.resolve()
            continue
        if a.lower() in ("q", "quit", "n", "no"):
            if a.lower() in ("n", "no"):
                continue_ = input("  Enter the directory path: ").strip() if sys.stdin.isatty() else ""
                if not continue_:
                    continue
                a = continue_
            else:
                return None
        d = Path(a).expanduser()
        d = (cur / d) if not d.is_absolute() else d
        if d.is_dir():
            cur = d.resolve()
        else:
            print(red(f"  not a directory: {d}"))


def _remember_confirmed(d: Path) -> None:
    if d == Path.home() or d == Path(d.anchor):
        return
    done = [x for x in load_state().get("confirmed_dirs", []) if x != str(d)]
    save_state(confirmed_dirs=(done + [str(d)])[-50:])


def atun_label(state: dict) -> str:
    """' (qwen3.8)': the model the saved Atun model login uses, shown in the menu; '' before the first login."""
    from atun.config import saved_state
    name = (state.get("model") if state.get("provider") == "atun-model" else "") or (saved_state("model") if saved_state("provider") == "atun-model" else "")
    short = str(name).split(":")[0].removeprefix("atun-")
    return f" ({short})" if short else ""


def choose_provider(state: dict) -> str:
    """Boot-time choice of where the model runs: local Ollama, the Gemini API, or Atun model (your own atun server, URL + token).
    Asks for what is missing (secrets hidden) and proves it works before saving it. Returns the provider."""
    from atun.config import get_api_key, saved_state
    from atun.llm.setup_provider import run_setup_atun, run_setup_provider
    have = bool(get_api_key("GEMINI_API_KEY", "GOOGLE_API_KEY"))
    atun_url = os.getenv("ATUN_REMOTE_URL") or state.get("remote_url") or saved_state("remote_url")
    atun_have = bool(atun_url and get_api_key("ATUN_REMOTE_TOKEN"))
    saved = state.get("provider", "ollama")
    from atun.llm.login import has_login
    have_claude, have_gpt = has_login("anthropic"), has_login("openai")
    opts = ["Local model (Ollama): private, no limits, ~20 tok/s on this GPU",
            "Gemini API (free tier): fast, ~1,000 requests/day, " + ("key found" if have else "needs your API key"),
            f"Atun model{atun_label(state)}: your own atun server, the model runs there (" + (str(atun_url) if atun_have else "needs its address and a token") + ")",
            "Set or replace the Gemini API key",
            "Set or replace the Atun model server address and token",
            "Claude (Anthropic API): paid, strongest for code, " + ("signed in" if have_claude else "sign in with an API key (opens your browser)"),
            "ChatGPT (OpenAI): " + ("signed in" if have_gpt else "sign in with your ChatGPT account (opens your browser) or an API key"),
            "Set or replace the Claude API key",
            "Set or replace the OpenAI API key",
            "DeepSeek API: paid, low cost, " + ("key found" if has_login("deepseek") else "needs your API key")]
    default = (1 if saved == "gemini" and have else 2 if saved == "atun-model" and atun_have else 5 if saved == "anthropic" and have_claude
               else 6 if saved == "openai" and have_gpt else 9 if saved == "deepseek" and has_login("deepseek") else 0)
    i = menu("Where should the model run?", opts, default)
    if i == 7 or i == 8:                                  # replace the Claude / OpenAI key, then use it
        if run_setup_provider("claude" if i == 7 else "openai", ask=getpass.getpass, force_ask=True) != 0:
            return "ollama"
        i = 5 if i == 7 else 6
    if i in (5, 6, 9):
        prov = {5: "anthropic", 6: "openai", 9: "deepseek"}[i]
        have_key = has_login(prov)
        if not have_key and run_setup_provider(prov) != 0:
            print(red("  that provider is not usable (see above): using the local model for now."))
            os.environ["ATUN_PROVIDER"] = "ollama"
            save_state(provider="ollama")
            return "ollama"
        os.environ["ATUN_PROVIDER"] = prov
        os.environ.pop("ATUN_MODEL", None)                 # the provider's own saved model decides, not a leftover local name
        save_state(provider=prov)
        return prov
    if i == 3:
        if run_setup_provider("gemini", key=None, ask=getpass.getpass) != 0:
            return "ollama"
        i = 1
    if i == 4:
        try:
            new_url = input("  Atun server address (e.g. https://atun.example.com): ").strip()
            new_token = getpass.getpass("  Token for that server (input is hidden): ").strip()
        except (EOFError, KeyboardInterrupt):
            return "ollama"
        if run_setup_atun(new_url, new_token) != 0:
            return "ollama"
        i = 2
    if i == 2:
        if run_setup_atun() != 0:                      # asks for the address/token when missing; otherwise re-checks the saved login against the server
            print(red("  Atun model is not usable (see above): using the local model for now."))
            os.environ["ATUN_PROVIDER"] = "ollama"
            save_state(provider="ollama")
            return "ollama"
        os.environ["ATUN_PROVIDER"] = "atun-model"
        save_state(provider="atun-model")
        return "atun-model"
    if i == 1:
        if not get_api_key("GEMINI_API_KEY", "GOOGLE_API_KEY") and run_setup_provider("gemini") != 0:
            return "ollama"
        os.environ["ATUN_PROVIDER"] = "gemini"
        save_state(provider="gemini")
        return "gemini"
    os.environ["ATUN_PROVIDER"] = "ollama"
    save_state(provider="ollama")
    return "ollama"
