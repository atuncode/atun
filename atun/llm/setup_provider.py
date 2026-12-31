"""`atun setup-provider gemini|claude|openai|deepseek|atun-model`: store an API key (owner-only file), check it works against the provider, show what it can use."""
import getpass
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, List, Optional, Tuple

from atun.config import CLOUD_DEFAULT_MODELS, cloud_model_key, get_api_key, keys_file, save_state_values, saved_state
from atun.llm.providers import (
    ANTHROPIC_URL,
    GEMINI_DEFAULT_POOL,
    GEMINI_FREE,
    MODEL_PREFERENCE,
    OPENAI_URL,
    get_provider,
)


def list_gemini_models(key: str, opener: Callable = urllib.request.urlopen) -> List[str]:
    """Models this key can call generateContent on. Raises RuntimeError with a readable reason when the key is rejected."""
    req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200", headers={"x-goog-api-key": key})
    try:
        with opener(req, timeout=30) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Google rejected the key (HTTP {e.code})") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"could not reach Google: {e}") from None
    return sorted(m["name"].removeprefix("models/") for m in data.get("models", [])
                  if "generateContent" in m.get("supportedGenerationMethods", []))


def _models_request(req: urllib.request.Request, who: str, opener: Callable) -> List[str]:
    try:
        with opener(req, timeout=30) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{who} rejected the key (HTTP {e.code})" if e.code in (401, 403) else f"{who} answered HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"could not reach {who}: {getattr(e, 'reason', e)}") from None
    except ValueError:
        raise RuntimeError(f"{who} did not answer like its API (is the address right?)") from None
    return [str(m.get("id", "")) for m in data.get("data", []) if m.get("id")]


def list_anthropic_models(key: str, opener: Callable = urllib.request.urlopen) -> List[str]:
    """Models this Anthropic key can use. Raises RuntimeError with a readable reason when the key is rejected."""
    req = urllib.request.Request(ANTHROPIC_URL + "/v1/models?limit=100", headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
    return sorted(_models_request(req, "Anthropic", opener))


NOT_CHAT = ("embedding", "tts", "whisper", "audio", "realtime", "transcribe", "image", "moderation", "dall-e", "davinci", "babbage", "search", "sora")


def list_openai_models(key: str, base_url: str = OPENAI_URL, opener: Callable = urllib.request.urlopen) -> List[str]:
    """Chat models the OpenAI key (or the OpenAI-compatible server) offers."""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    ids = _models_request(urllib.request.Request(base_url.rstrip("/") + "/models", headers=headers), "OpenAI" if "openai.com" in base_url else base_url, opener)
    if "openai.com" in base_url:
        ids = [i for i in ids if re.match(r"^(gpt-|chatgpt-|o\d)", i) and not any(w in i for w in NOT_CHAT)]
    return sorted(ids)


def list_deepseek_models(key: str, opener: Callable = urllib.request.urlopen) -> List[str]:
    from atun.llm.deepseek import DEEPSEEK_URL
    req = urllib.request.Request(DEEPSEEK_URL + "/models", headers={"Authorization": f"Bearer {key}"})
    return sorted(_models_request(req, "DeepSeek", opener))


def pick_model(provider: str, available: List[str]) -> str:
    """Keep the model the person already chose if the key can use it, else the best known one it can, else the first it offers."""
    current = saved_state(cloud_model_key(provider))
    if current and current in available:
        return current
    for m in MODEL_PREFERENCE.get(provider, ()):
        if m in available:
            return m
    return available[0] if available else CLOUD_DEFAULT_MODELS.get(provider, "")


def store_key(name: str, value: str) -> None:
    """Add or replace NAME=value in keys.env, readable by the owner only."""
    f = keys_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    lines = [ln for ln in (f.read_text().splitlines() if f.exists() else []) if not ln.startswith(name + "=")]
    f.write_text("\n".join(lines + [f"{name}={value}"]) + "\n")
    if os.name == "posix":
        f.chmod(0o600)


def run_setup_provider(provider: str, key: Optional[str] = None, opener: Callable = urllib.request.urlopen,
                       ask: Callable[[str], str] = getpass.getpass, url: Optional[str] = None, force_ask: bool = False) -> int:
    p = get_provider(provider)
    if p.kind == "atun":
        return run_setup_atun(url, key, opener, ask)
    if p.kind in ("anthropic", "openai", "deepseek"):
        return run_setup_cloud(p, key, opener, ask, force_ask)
    if p.kind != "gemini":
        print(f"{p.name} needs no key setup here (ollama is local)", file=sys.stderr)
        return 0 if p.local else 1
    from atun.llm.login import ask_for_key
    key = key or ("" if force_ask else get_api_key(*p.key_envs))
    models: List[str] = []
    for attempt in range(3 if not key else 1):                 # a key typed by a person may be wrong: let them try again
        key = key or ask_for_key("gemini", ask)
        if not key:
            print("no key given", file=sys.stderr)
            return 1
        try:
            models = list_gemini_models(key, opener)
            break
        except RuntimeError as e:
            print(f"[atun] {e}", file=sys.stderr)
            if attempt == 2 or not sys.stdin.isatty() or ask is not getpass.getpass:
                return 1
            key = ""
    if not models:
        return 1
    store_key(p.key_envs[0], key)
    save_state_values(provider="gemini")
    free = [m for m in GEMINI_FREE if m in models]
    print(f"key accepted; stored in {keys_file()} (owner-only). {len(models)} models available to it.")
    print("free-tier models atun knows (requests/min, tokens/min, requests/day; edit limits.json if yours differ):")
    for m in free:
        lim = GEMINI_FREE[m]
        mark = "  <- default pool" if m in GEMINI_DEFAULT_POOL else ""
        print(f"  {m:<26} {lim.rpm:>3}/min  {lim.tpm:>9,}/min  {lim.rpd:>6,}/day{mark}")
    print("atun now uses Gemini by default; the local model is the fallback. In the terminal: /model, /quota.")
    return 0


def run_chatgpt_login(say: Callable[[str], None] = print, **kw) -> int:
    """Sign in with the ChatGPT account (browser, loopback), pick a model the plan offers, and make ChatGPT-on-the-plan the OpenAI provider."""
    from atun.llm import chatgpt
    from atun.llm.login import _stdin_pressed
    from atun.llm.providers import MODEL_PREFERENCE
    if sys.stdin.isatty():
        kw.setdefault("stop", lambda: _stdin_pressed(0.0))              # Enter gives up the wait (the OpenAI page may be one you cannot get past)
    try:
        rec = chatgpt.login(say, **kw)
    except chatgpt.ChatGPTAuthError as e:
        print(f"[atun] {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[atun] cancelled", file=sys.stderr)
        return 1
    try:
        names = chatgpt.models()
    except chatgpt.ChatGPTAuthError:
        names = []
    saved = saved_state(cloud_model_key("openai"))
    model = saved if saved in names else next((m for m in MODEL_PREFERENCE["openai"] if m in names), names[0] if names else (saved or CLOUD_DEFAULT_MODELS["openai"]))
    save_state_values(provider="openai", openai_auth="chatgpt", openai_base_url=chatgpt.RESOURCE, **{cloud_model_key("openai"): model})
    print(f"signed in as {rec.get('email') or 'your ChatGPT account'}. " + (f"{len(names)} model(s) on your plan: " + ", ".join(names[:10]) + (" ..." if len(names) > 10 else "") if names
                                                                         else "atun could not list the plan's models; it will try " + model))
    print(f"atun now uses {model} on your ChatGPT plan (Plus or Pro). Usage counts against your plan: {chatgpt.USAGE_URL}   /model local comes back to your machine.")
    return 0


def _openai_how(ask: Callable, choose: Optional[Callable]) -> str:
    """'chatgpt' (sign in with the account in the browser) or 'key' (an API key): asked when a person is at the terminal; OPENAI_AUTH decides when set."""
    forced = os.environ.get("OPENAI_AUTH", "").lower()
    if forced in ("chatgpt", "account"):
        return "chatgpt"
    if forced in ("key", "apikey", "api"):
        return "key"
    if not (ask is getpass.getpass and sys.stdin.isatty()):
        return "key"                                                 # scripts and tests: the API key path, as before
    i = (choose or _pick)("Sign in to OpenAI how?", ["With your ChatGPT account: your browser opens, you approve atun, and it uses your ChatGPT plan (Plus or Pro)",
                                                    "With an OpenAI API key: billed to your API account"], 0)
    return "chatgpt" if i == 0 else "key"


def run_setup_cloud(p, key: Optional[str], opener: Callable = urllib.request.urlopen, ask: Callable[[str], str] = getpass.getpass, force_ask: bool = False) -> int:
    """Claude (Anthropic) and ChatGPT (OpenAI, or any OpenAI-compatible server): ask for the key hidden, prove it against the API, store it owner-only,
    choose a model the key can really use, and make this the provider."""
    from atun.llm.factory import is_openai_cloud, openai_base_url
    label = {"anthropic": "Claude (Anthropic)", "deepseek": "DeepSeek"}.get(p.kind, "ChatGPT (OpenAI)")
    base = ""
    if p.kind == "openai":
        base = openai_base_url() if (os.getenv("OPENAI_BASE_URL") or saved_state("openai_base_url")) else OPENAI_URL
        if "api.openai.com" in base and not key and _openai_how(ask, None) == "chatgpt":
            if run_chatgpt_login() == 0:
                return 0
            if not (ask is getpass.getpass and sys.stdin.isatty()):
                return 1
            try:
                if input("  Use an OpenAI API key instead? (billed to your API account, not your ChatGPT plan) [Y/n] ").strip().lower() in ("n", "no"):
                    return 1
            except (EOFError, KeyboardInterrupt):
                return 1
        save_state_values(openai_auth="apikey")
    cloud = p.kind in ("anthropic", "deepseek") or is_openai_cloud(base)
    if p.kind == "anthropic" and sys.stdin.isatty() and ask is getpass.getpass and not key:
        print("  Claude accounts (Pro/Max) can only sign in inside Claude Code: Anthropic does not allow other apps to offer that. atun uses an API key from the Anthropic Console.")
    from atun.llm.login import ask_for_key
    key = key or ("" if force_ask else get_api_key(*p.key_envs))
    models: List[str] = []
    for attempt in range(3 if (cloud and not key) else 1):      # a key typed by a person may be wrong: let them try again
        if not key and cloud:
            key = ask_for_key(p.name, ask)
            if not key:
                print("no key given", file=sys.stderr)
                return 1
        try:
            if p.kind == "openai":
                models = list_openai_models(key or "", base, opener)
            else:
                models = (list_anthropic_models if p.kind == "anthropic" else list_deepseek_models)(key, opener)
            break
        except RuntimeError as e:
            print(f"[atun] {e}", file=sys.stderr)
            if attempt == 2 or not sys.stdin.isatty() or ask is not getpass.getpass or not cloud:
                return 1
            key = ""
    if not models:
        print(f"[atun] the key works but {label} lists no chat model for it", file=sys.stderr)
        return 1
    if key:
        store_key(p.key_envs[0], key)
    model = pick_model(p.name, models)
    values = {"provider": p.name, cloud_model_key(p.name): model}
    if p.kind == "openai":
        values["openai_base_url"] = base
    save_state_values(**values)
    print("key accepted; " + (f"stored in {keys_file()} (owner-only). " if key else "") + f"{len(models)} model(s) available to it.")
    print("  " + ", ".join(models[:12]) + (" ..." if len(models) > 12 else ""))
    print(f"atun now uses {label} with {model}. Change the model with /model or ATUN_MODEL; go back to your machine with /model local.")
    if cloud:
        print("  note: your prompts and the file contents the agent reads are sent to the provider. Use a local model for private code.")
    return 0


def _pick(title: str, options: List[str], default: int = 0) -> int:
    """A plain numbered chooser for when the caller (the terminal UI) passes none."""
    print(f"\n{title}")
    for n, o in enumerate(options, 1):
        print(f"  {n}) {o}")
    try:
        a = input(f"  choose [1-{len(options)}, Enter={default + 1}] ").strip()
    except (EOFError, KeyboardInterrupt):
        return len(options) - 1
    return int(a) - 1 if a.isdigit() and 1 <= int(a) <= len(options) else default


def run_login(provider: str = "", ask: Callable[[str], str] = getpass.getpass, choose: Optional[Callable[[str, list, int], int]] = None) -> int:
    """`atun login [claude|chatgpt|gemini]` and `/login`: pick a provider (the list shows who is signed in), then the guided sign-in:
    the browser opens on the provider's key page, the key comes from the clipboard or a paste, and it is checked before it is saved."""
    from atun.llm.login import status
    if provider:
        return run_setup_provider(get_provider(provider).name, ask=ask, force_ask=True)
    rows = status()
    options = [f"{label:<8} " + ("signed in (key stored)" if has else "not signed in") for _p, label, has in rows]
    i = (choose or _pick)("Sign in to which provider?", options + ["Cancel"], 0)
    if i >= len(rows):
        return 0
    return run_setup_provider(rows[i][0], ask=ask, force_ask=True)


# ---------------------------------------------------------------- Atun model: your own atun server (server/)
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def normalize_server_url(raw: str) -> str:
    """https://host[:port] without any path. Plain http is only accepted for this machine: the token would travel in clear text."""
    raw = raw.strip()
    if not raw:
        raise ValueError("no URL given")
    if "://" not in raw:
        raw = "https://" + raw
    u = urllib.parse.urlparse(raw)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError(f"not a usable URL: {raw}")
    if u.scheme == "http" and u.hostname not in LOCAL_HOSTS:
        raise ValueError("refusing http://: your token would travel unencrypted. Use the https:// address of the server")
    return f"{u.scheme}://{u.netloc}"


def probe_atun_server(url: str, token: str, opener: Callable = urllib.request.urlopen) -> Tuple[List[str], str]:
    """(models the server offers to this token, '') or ([], the reason it cannot be used, in words a person can act on)."""
    req = urllib.request.Request(url + "/ollama/api/tags", headers={"Authorization": f"Bearer {token}"})
    try:
        with opener(req, timeout=20) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        why = {401: "the server did not accept this token (wrong, expired or revoked): create a new one with `atun server token create NAME` on the server",
               403: "this token has no 'model' scope: on the server run `atun server token create NAME --scope model`",
               404: "that address answers, but it is not an atun server (nothing at /ollama): check the URL",
               429: "the server locked this address out after too many wrong tokens: wait a while (up to 15 minutes) and try again",
               400: "the server refused the request: its allowed host name probably does not match this address (ATUN_ALLOWED_HOSTS)",
               }.get(e.code, f"the server answered HTTP {e.code}")
        if e.code in (502, 503, 504):
            why = "the server is up but the model is not answering yet (still downloading or loading?): `atun server logs -f model-init`"
        return [], why
    except urllib.error.URLError as e:
        r = e.reason
        if isinstance(r, ssl.SSLCertVerificationError):
            detail = getattr(r, "verify_message", None) or r
            return [], f"the server's certificate is not valid for this address ({detail}): check the URL and the certbot certificate"
        return [], f"could not reach the server: {r}"
    except (TimeoutError, OSError) as e:
        return [], f"could not reach the server: {e}"
    except ValueError:
        return [], "the address answered, but not like an atun server"
    return [m.get("name", "") for m in data.get("models", []) if m.get("name")], ""


def server_window(url: str, token: str, opener: Callable = urllib.request.urlopen) -> int:
    """The context window the server runs its model with (it says so in its /api/tags answer); 0 when it does not say (an older server) or cannot be reached."""
    req = urllib.request.Request(url + "/ollama/api/tags", headers={"Authorization": f"Bearer {token}"})
    try:
        with opener(req, timeout=20) as r:
            return max(0, int((json.load(r).get("atun") or {}).get("num_ctx") or 0))
    except (OSError, ValueError, TypeError):
        return 0


def run_setup_atun(url: Optional[str] = None, token: Optional[str] = None, opener: Callable = urllib.request.urlopen,
                   ask: Callable[[str], str] = getpass.getpass, ask_visible: Callable[[str], str] = input) -> int:
    """`atun setup-provider atun-model`: asks for the server address and token (hidden), proves them against the running server, and only then saves
    the token (keys.env, owner-only; address and model in the saved state). The address is remembered as the default even when the login fails.
    When it fails and you are at the keyboard it asks again right away: a new token when the old one expired or was revoked, a retry or another
    address when the server could not be reached or its certificate is wrong. Given a token on the command line it tries once."""
    from atun.config import saved_state
    typed_token = token is not None
    use_saved_token = True
    try:
        for attempt in range(3):
            default = url or os.getenv("ATUN_REMOTE_URL") or saved_state("remote_url")
            try:
                url = normalize_server_url(default or ask_visible("Atun server address (e.g. https://atun.example.com): "))
            except ValueError as e:
                print(f"[atun] {e}", file=sys.stderr)
                if typed_token:
                    return 1
                url = None
                continue
            save_state_values(remote_url=url)                         # the address is not a secret: it is the default next time, whatever happens below
            tok = (token or (get_api_key("ATUN_REMOTE_TOKEN") if use_saved_token else "") or ask("Token for that server (input is hidden): ")).strip()
            if not tok.startswith("atun_"):
                print("[atun] that does not look like an atun token (they start with atun_). Create one on the server: atun server token create NAME", file=sys.stderr)
                why, models, rejected = "", [], True  # type: ignore[var-annotated]
            else:
                models, why = probe_atun_server(url, tok, opener)
                rejected = "did not accept this token" in why
            if tok.startswith("atun_") and why:
                print(f"[atun] {why}", file=sys.stderr)
            if tok.startswith("atun_") and not why and not models:
                print("[atun] the server accepted the token but offers no model yet (is the download finished? atun server logs -f model-init)", file=sys.stderr)
                return 1
            if tok.startswith("atun_") and not why:
                break
            if typed_token or attempt == 2:
                return 1
            token = None
            if rejected:                                              # expired / revoked / wrong: it needs a new one, the saved one is no use
                use_saved_token = False
                print("[atun] log in again with a new token (`atun server token create NAME` on the server).", file=sys.stderr)
            else:
                again = ask_visible(f"Try again [Enter] · another address [type it] · cancel [n] ({url}): ").strip()
                if again.lower() in ("n", "no", "q", "cancel"):
                    return 1
                if again and again.lower() not in ("y", "yes"):
                    url = again
    except (EOFError, KeyboardInterrupt):
        print("", file=sys.stderr)
        return 1
    model = "atun-qwen3.8" if "atun-qwen3.8" in models or "atun-qwen3.8:latest" in models else models[0]
    model = next((m for m in models if m.split(":")[0] == model.split(":")[0]), model)
    store_key("ATUN_REMOTE_TOKEN", tok)
    save_state_values(provider="atun-model", remote_url=url, model=model, remote_model=model)
    window = server_window(url, tok, opener)
    if window:
        save_state_values(remote_num_ctx=window)                   # the client sizes its history for the server's real window: nothing to set by hand
    print(f"connected to {url}: login accepted, model {model} ({len(models)} offered). Token stored in {keys_file()} (owner-only); the model runs on the server"
          + (f" with a {window:,}-token context window." if window else "."))
    print("atun now uses it by default. To go back: pick the local model in the startup menu, or `atun setup-provider ollama`.")
    return 0


def logout_atun() -> int:
    """Forget the Atun model login: the token leaves keys.env, the address leaves the saved state, and the provider goes back to the local model."""
    f = keys_file()
    had = False
    if f.exists():
        lines = f.read_text().splitlines()
        kept = [ln for ln in lines if not ln.startswith("ATUN_REMOTE_TOKEN=")]
        had = len(kept) != len(lines)
        f.write_text("\n".join(kept) + ("\n" if kept else ""))
        if os.name == "posix":
            f.chmod(0o600)
    save_state_values(provider="ollama", remote_url="", remote_model="")
    print("Atun model login removed from this machine (the token itself stays valid until you revoke it on the server: `atun server token revoke NAME`)."
          if had else "there was no saved Atun model login.")
    return 0
