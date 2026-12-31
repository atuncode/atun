"""Guided sign-in for Claude, ChatGPT and Gemini: open the provider's key page in the default browser, let the person sign in and create a key, then
take it from the clipboard (one Enter) or from what they paste. Pasting by hand always works: no browser (an SSH session, a server, a headless box),
a browser that fails to open, or a clipboard tool that is missing just means that step is skipped and the paste prompt is all that is left.

An API key cannot be handed over automatically: the providers issue keys to a signed-in person on their own page, and subscriptions (Claude Pro,
ChatGPT Plus, a Google account) do not include API access that other programs may use. So the browser is for the sign-in and for creating the key;
the key itself reaches atun through the clipboard or the paste, is checked against the provider's API, and is stored owner-only (setup_provider.py)."""
import getpass
import os
import re
import shutil
import subprocess
import sys
import time
import webbrowser
from typing import Callable, Dict, List, Optional, Tuple

from atun.config import display_usable

# provider -> (what the page is called, the page where a signed-in person creates a key, what a key looks like)
KEY_PAGES: Dict[str, Tuple[str, str, "re.Pattern[str]"]] = {
    "gemini": ("Google AI Studio", "https://aistudio.google.com/apikey", re.compile(r"^AIza[0-9A-Za-z_\-]{30,}$")),
    "anthropic": ("the Anthropic Console", "https://console.anthropic.com/settings/keys", re.compile(r"^sk-ant-[A-Za-z0-9_\-]{20,}$")),
    "openai": ("the OpenAI Platform", "https://platform.openai.com/api-keys", re.compile(r"^sk-[A-Za-z0-9_\-]{20,}$")),
    "deepseek": ("the DeepSeek Platform", "https://platform.deepseek.com/api_keys", re.compile(r"^sk-[A-Za-z0-9]{20,}$")),
}
LABELS = {"gemini": "Gemini", "anthropic": "Claude", "openai": "ChatGPT", "deepseek": "DeepSeek"}
PASTE_ONLY = {"deepseek"}
CLIPBOARD_TOOLS = (["wl-paste", "-n"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "-ob"], ["pbpaste"],
                   ["powershell", "-NoProfile", "-Command", "Get-Clipboard"])


def is_wsl(read: Callable[[], str] = lambda: open("/proc/version").read()) -> bool:
    try:
        return "microsoft" in read().lower()
    except OSError:
        return False


def can_open_browser(env: Optional[dict] = None, platform: str = "", tty: Optional[bool] = None, wsl: Optional[bool] = None) -> bool:
    """A graphical browser can be shown to this person: they are at a terminal and there is a desktop to open it on (macOS, Windows, WSL, or an X11/Wayland
    display, which an SSH session with X forwarding also has). ATUN_OPEN_BROWSER=0 turns it off, =1 tries even when none of that is detected."""
    e = os.environ if env is None else env
    plat = platform or sys.platform
    flag = str(e.get("ATUN_OPEN_BROWSER", "")).lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return True
    if (sys.stdin.isatty() or sys.stdout.isatty() if tty is None else tty) is False:
        return False
    if plat in ("darwin", "win32") or (is_wsl() if wsl is None else wsl):
        return True
    if env is None:                                                         # the real environment: DISPLAY alone proves nothing on a server
        return display_usable()
    return bool(e.get("DISPLAY") or e.get("WAYLAND_DISPLAY"))               # SSH without a display: nothing to open it on


def launchers(url: str, platform: str = "", wsl: Optional[bool] = None) -> List[List[str]]:
    """The commands that open a URL in the default browser, in the order to try them."""
    plat = platform or sys.platform
    if plat == "darwin":
        return [["open", url]]
    if plat == "win32":
        return [["cmd", "/c", "start", "", url]]
    out = [["wslview", url], ["powershell.exe", "-NoProfile", "-Command", "Start-Process", url], ["cmd.exe", "/c", "start", "", url]] if (is_wsl() if wsl is None else wsl) else []
    return out + [["xdg-open", url], ["gio", "open", url], ["kde-open", url], ["kde-open5", url], ["kioclient", "exec", url], ["kioclient5", "exec", url],
                  ["gnome-open", url], ["sensible-browser", url], ["x-www-browser", url]]


def open_page(url: str, opener: Optional[Callable[[str], bool]] = None, launch: Optional[Callable] = None, which: Optional[Callable] = None,
              platform: str = "", wsl: Optional[bool] = None) -> bool:
    """Open `url` in the default browser: Python's own launcher first (it honours $BROWSER), then every desktop opener there is, one after another, until one
    accepts it. True when something took it; False means the caller prints the address for the person to open."""
    opener, launch, which = opener or webbrowser.open, launch or subprocess.Popen, which or shutil.which        # looked up now: a test can fence them off
    try:
        if opener(url):
            return True
    except Exception:
        pass
    for cmd in launchers(url, platform, wsl):
        if not which(cmd[0]):
            continue
        try:
            p = launch(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                if p.wait(timeout=4) == 0:              # the opener handed the page to the browser
                    return True
            except subprocess.TimeoutExpired:
                return True                              # still running: it is waiting for the browser to start, which is a yes
        except Exception:
            continue
    return False


def hyperlink(url: str) -> str:
    """The address as a clickable link in terminals that support it (OSC 8); plain text elsewhere."""
    return f"\033]8;;{url}\033\\{url}\033]8;;\033\\" if sys.stdout.isatty() and os.environ.get("TERM", "") not in ("", "dumb", "linux") else url


def clipboard_text(run: Optional[Callable] = None, which: Optional[Callable] = None) -> str:
    """What is on the clipboard ('' when nothing can be read). Only called when the person pressed Enter to ask for exactly that."""
    run, which = run or subprocess.run, which or shutil.which
    for cmd in CLIPBOARD_TOOLS:
        if which(cmd[0]):
            try:
                r = run(cmd, capture_output=True, text=True, timeout=3)
                if r.returncode == 0:
                    return (r.stdout or "").strip()[:500]
            except Exception:
                continue
    return ""


def looks_like_key(provider: str, text: str) -> bool:
    page = KEY_PAGES.get(provider)
    return bool(page and page[2].match((text or "").strip()))


def _stdin_pressed(timeout: float) -> bool:
    """True when the person pressed Enter at the terminal within `timeout` seconds (the line is consumed). False on Windows, where this cannot be waited for."""
    try:
        import select
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
    except (ImportError, OSError, ValueError):
        return False
    if ready:
        sys.stdin.readline()
    return bool(ready)


def watch_clipboard(provider: str, clip: Callable[[], str], say: Callable[[str], None] = print, seconds: float = 180, poll: float = 1.0,
                    pressed: Optional[Callable[[float], bool]] = None, clock: Callable[[], float] = time.monotonic) -> str:
    """After the browser opens: wait for the person to click Copy on the provider's page, and take the key the moment it appears on the clipboard.
    Only text shaped like THIS provider's key is ever taken, nothing else is kept or shown, and it stops after `seconds`, on Enter, or on Ctrl+C.
    What was already on the clipboard when it started is ignored (an old key from last time must not be picked up by accident)."""
    pressed = pressed or _stdin_pressed
    label = LABELS.get(provider, provider)
    say(f"  Waiting for the key: click Copy on the page and atun takes it from your clipboard (it only looks for a {label}-shaped key). "
        f"Press Enter to paste by hand instead.")
    start = clock()
    initial = clip()
    try:
        while clock() - start < seconds:
            if pressed(poll):
                return ""
            text = clip()
            if text and text != initial and looks_like_key(provider, text):
                say(f"  got the {label} key from your clipboard")
                return text.strip()
    except KeyboardInterrupt:
        pass
    return ""


def ask_for_key(provider: str, ask: Callable[[str], str] = getpass.getpass, say: Callable[[str], None] = print, interactive: Optional[bool] = None,
                opener: Optional[Callable[[str], bool]] = None, clip: Optional[Callable[[], str]] = None, attempts: int = 3) -> str:
    """The key, or '' when the person gave up. With `interactive` (a person at a terminal) the browser is opened on the provider's key page and an
    empty answer means 'take it from my clipboard'; otherwise it is just the hidden paste prompt."""
    if interactive is None:
        interactive = ask is getpass.getpass and sys.stdin.isatty()
    opener = opener or open_page                                   # looked up now, so a test can swap in a fake that never launches anything
    clip = clip or clipboard_text
    page, url = (KEY_PAGES[provider][0], KEY_PAGES[provider][1]) if provider in KEY_PAGES else ("the provider's site", "")
    label = LABELS.get(provider, provider)
    if provider in PASTE_ONLY:                                     # no browser, no clipboard watching: the address, then the prompt
        if url:
            say(f"  Create an API key at {hyperlink(url)} and paste it here.")
        try:
            return (ask(f"Paste your {label} API key (input is hidden, Enter cancels): ") or "").strip()
        except (EOFError, KeyboardInterrupt):
            say("")
            return ""
    if interactive and url:
        opened = can_open_browser() and opener(url)
        if opened:
            say(f"  Opened {page} in your default browser: sign in, create an API key (name it \"atun\"), and copy it.   ({hyperlink(url)})")
        else:
            say(f"  Could not open a browser from here. Open this page yourself (on any device), sign in and create a key:\n    {hyperlink(url)}")
        if opened and str(os.environ.get("ATUN_WATCH_CLIPBOARD", "1")).lower() not in ("0", "false", "no", "off") and ask is getpass.getpass:
            got = watch_clipboard(provider, clip)
            if got:
                return got
        prompt = (f"  Paste the {label} key here (input is hidden), or press Enter to use the key you just copied,\n"
                  f"  or type b to open the page again, q to cancel: ")
    else:
        prompt = f"Paste your {label} API key (input is hidden): "
    for _ in range(attempts):
        answer = (ask(prompt) or "").strip()
        if answer.lower() in ("q", "quit", "cancel", "exit"):
            return ""
        if interactive and answer.lower() in ("b", "browser", "open") and url:
            if not opener(url):
                say(f"  could not open it: {url}")
            continue
        if answer == "":
            if not interactive:
                return ""
            text = clip()
            if looks_like_key(provider, text):
                say(f"  using the {label} key from your clipboard")
                return text
            say("  nothing that looks like a key is on the clipboard: copy it on the page, or paste it here by hand")
            continue
        if not looks_like_key(provider, answer):
            say(f"  (that does not look like a {label} key, but it will be checked with {label} itself)")
        return answer
    return ""


def status() -> List[Tuple[str, str, bool]]:
    """(provider, label, has a stored key) for the three cloud providers, in the order a person would pick them."""
    from atun.config import get_api_key
    from atun.llm import chatgpt
    from atun.llm.providers import get_provider
    return [(p, LABELS[p], bool(get_api_key(*get_provider(p).key_envs)) or (p == "openai" and chatgpt.signed_in())) for p in ("anthropic", "openai", "gemini", "deepseek")]


def has_login(provider: str) -> bool:
    """A stored key, or (OpenAI) a ChatGPT account sign-in, exists for this provider."""
    from atun.llm.providers import get_provider
    name = get_provider(provider).name
    return any(has for p, _label, has in status() if p == name)


def logout(provider: str) -> bool:
    """Remove the stored key of one cloud provider; False when there was none. If it was the provider in use, atun goes back to the local model."""
    from atun.config import get_settings, keys_file, save_state_values
    from atun.llm.providers import get_provider
    p = get_provider(provider)
    f = keys_file()
    names = set(p.key_envs)
    lines = f.read_text().splitlines() if f.exists() else []
    kept = [ln for ln in lines if ln.split("=", 1)[0].strip() not in names]
    account = False
    if p.name == "openai":                                          # a ChatGPT account sign-in is signed out too (the refresh token is revoked at OpenAI)
        from atun.llm import chatgpt
        if chatgpt.signed_in():
            note = chatgpt.logout()
            account = True
            if note:
                print(f"  {note}")
        save_state_values(openai_auth="")
    if len(kept) == len(lines) and not account:
        return False
    if len(kept) != len(lines):
        f.write_text("\n".join(kept) + ("\n" if kept else ""))
        if os.name == "posix":
            f.chmod(0o600)
    if get_settings().provider == p.name:
        save_state_values(provider="ollama")
        os.environ["ATUN_PROVIDER"] = "ollama"
    return True
