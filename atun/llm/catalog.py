"""What can /model choose from, and how to move between them without leaving memory occupied.

Local models come from Ollama (what is installed, what is loaded); API models from the provider limits table. Moving
to an API model unloads the local one; moving to a local model reuses it when loaded, loads it otherwise, and unloads
any other local model first (the iGPU holds one big model at a time)."""
from dataclasses import dataclass
from typing import Callable, List, Optional

from atun.config import CLOUD_DEFAULT_MODELS, cloud_model_key, get_api_key, get_settings, saved_state
from atun.llm import ollama
from atun.llm.providers import GEMINI_DEFAULT_POOL, GEMINI_FREE, MODEL_PREFERENCE

KINDS = {
    "gemini-3.1-flash-lite": ("Flash-Lite: fast, cheap, good for tool use", "default pool"),
    "gemini-3.5-flash-lite": ("Flash-Lite, newer: fast, cheap", "default pool"),
    "gemini-3.8-flash": ("Flash: stronger reasoning, tiny free quota", "often overloaded (503)"),
    "gemini-3.6-flash": ("Flash: stronger reasoning, tiny free quota", ""),
    "gemini-3-flash-preview": ("Flash preview: experimental", "may change"),
    "gemma-4-31b-it": ("Gemma 31B open model: slower, huge daily quota", "16k tokens/min cap: long prompts get throttled"),
    "gemma-4-26b-a4b-it": ("Gemma 26B MoE open model: quick, huge daily quota", "16k tokens/min cap"),
}


SIGNED_IN, NEEDS_LOGIN = "signed in", "needs sign-in: pick it"


@dataclass
class Entry:
    key: str                 # what /model accepts: "local:<name>" or "gemini:<name>" or "gemini"
    name: str
    where: str               # local | Google API
    kind: str
    limits: str
    status: str
    active: bool = False
    provider: str = ""       # ollama | gemini | anthropic | openai | atun-model


def _limits(m: str) -> str:
    l = GEMINI_FREE[m]
    return f"{l.rpm}/min · {l.rpd:,}/day" + (f" · {l.tpm // 1000}k tok/min" if l.tpm < 100_000 else "")


def entries(url: Optional[str] = None, have_key: bool = True) -> List[Entry]:
    s = get_settings()
    url = url or s.ollama_url
    out: List[Entry] = []
    up = False
    try:
        up = ollama.server_up(url)
        local = ollama.list_models(url) if up else []
        loaded = ollama.loaded_names(url) if local else []
    except Exception:
        local, loaded = [], []
    if not up:                                        # the server is stopped (normal while the API is in use): list what is on disk
        try:
            local = ollama.installed_offline()
        except Exception:
            local = []
    for name, size in local:
        is_loaded = any(n in (name, f"{name}:latest") for n in loaded)
        out.append(Entry(f"local:{name}", name, "local", f"your GPU, {size / 1e9:.1f} GB on disk", "none (your GPU, ~20 tok/s)",
                         "loaded" if is_loaded else "on disk" if up else "on disk (Ollama stopped: starts when picked)",
                         s.provider == "ollama" and name == s.model))
    out.append(atun_entry(s.provider == "atun-model"))
    out.append(Entry("gemini", "gemini (free tier)", "Google API", "alternates " + " + ".join(GEMINI_DEFAULT_POOL) + ", local as fallback",
                     "~1,000/day combined", SIGNED_IN if have_key else NEEDS_LOGIN,
                     s.provider == "gemini"))                          # ONE row: a specific model is `/model gemini:<name>` (see GEMINI_FREE)
    for e in out:
        e.provider = e.provider or ("ollama" if e.where == "local" else "atun-model" if e.kind == "atun" else "gemini")
    out += cloud_entries(s)
    return out


CLOUD = {"anthropic": ("Anthropic API", "Claude", "ANTHROPIC_API_KEY", "claude"), "openai": ("OpenAI API", "ChatGPT", "OPENAI_API_KEY", "openai"),
         "deepseek": ("DeepSeek API", "DeepSeek", "DEEPSEEK_API_KEY", "deepseek")}
CLOUD_NOTES = {"claude-sonnet-5-5": "balanced: the usual choice for coding", "claude-opus-5-5": "strongest, slowest, dearest", "claude-haiku-5-5": "fastest and cheapest",
               "gpt-5": "OpenAI's flagship", "gpt-5-mini": "faster and cheaper", "gpt-4.1": "strong at code, no reasoning step",
               "deepseek-flash": "cheap and fast", "deepseek-v4-pro": "DeepSeek's larger model, no images"}


def cloud_entries(s=None) -> List[Entry]:
    """Claude and ChatGPT rows: the models atun knows, plus the one in use when it is not among them. Needs a key; picking a row without one sets it up."""
    from atun.llm import chatgpt
    from atun.llm.factory import is_openai_cloud
    s = s or get_settings()
    out: List[Entry] = []
    for prov, (where, label, env, _cmd) in CLOUD.items():
        has = bool(get_api_key(env)) or (prov == "openai" and (chatgpt.signed_in() or not is_openai_cloud()))
        m = s.model if s.provider == prov else (saved_state(cloud_model_key(prov)) or CLOUD_DEFAULT_MODELS[prov])      # ONE row per provider: other models are /model claude:<id>
        models = [m]
        if prov == "deepseek" and has:                         # it offers only a few: list them all, so switching is one pick
            from atun.llm.providers import MODEL_PREFERENCE
            models = list(dict.fromkeys([*MODEL_PREFERENCE[prov], m]))
        for name in models:
            out.append(Entry(f"{prov}:{name}", name, where, f"{label}: " + CLOUD_NOTES.get(name, "your model"), "pay per use (your account's limits)",
                             SIGNED_IN if has else NEEDS_LOGIN, s.provider == prov and name == m, prov))
    return out


def gemini_entry(model: str, have_key: Optional[bool] = None, active: bool = False) -> Entry:
    """One specific Gemini model (`/model gemini:gemma-4-31b-it`, or just the model's name)."""
    if have_key is None:
        have_key = bool(get_api_key("GEMINI_API_KEY", "GOOGLE_API_KEY"))
    note = KINDS.get(model, ("a model you named", ""))
    return Entry(f"gemini:{model}", model, "Google API", note[0], _limits(model) if model in GEMINI_FREE else "your key's limits",
                 SIGNED_IN if have_key else NEEDS_LOGIN, active, "gemini")


def custom_cloud_entry(token: str) -> Optional[Entry]:
    """`/model claude:<any model id>` or `/model gpt:<any model id>`: a model atun has no row for."""
    head, _, name = token.strip().partition(":")
    prov = {"claude": "anthropic", "anthropic": "anthropic", "gpt": "openai", "chatgpt": "openai", "openai": "openai", "deepseek": "deepseek", "ds": "deepseek"}.get(head.lower())
    if not prov or not name.strip():
        return None
    where, label = CLOUD[prov][0], CLOUD[prov][1]
    return Entry(f"{prov}:{name.strip()}", name.strip(), where, f"{label}: a model you named", "pay per use (your account's limits)", SIGNED_IN if get_api_key(CLOUD[prov][2]) else NEEDS_LOGIN, False, prov)


def atun_entry(active: bool) -> Entry:
    """The row for your own atun server: named after the model it serves, e.g. 'Atun model (qwen3.8)'. No network call here: 'logged in' means the
    address and token are saved; picking the row checks them against the server."""
    import os
    import urllib.parse

    from atun.config import get_api_key, saved_state
    url = os.getenv("ATUN_REMOTE_URL") or saved_state("remote_url")
    logged = bool(url and get_api_key("ATUN_REMOTE_TOKEN"))
    model = saved_state("remote_model").split(":")[0].removeprefix("atun-")
    host = urllib.parse.urlparse(url).netloc if url else ""
    return Entry("atun-model", f"Atun model ({model})" if model else "Atun model", "Atun server", "atun",
                 "none (your server's GPU)", f"logged in: {host}" if logged else "needs login: pick it to set up", active)


def _pool() -> list:
    from atun.llm.factory import gemini_models
    try:
        return list(gemini_models())
    except Exception:
        return []


def find(token: str, items: List[Entry]) -> Optional[Entry]:
    t = token.strip().lower()
    if t.isdigit() and 1 <= int(t) <= len(items):
        return items[int(t) - 1]
    for e in items:
        if t in (e.key.lower(), e.name.lower()):
            return e
    if t in ("atun", "atun model", "server"):
        return next((e for e in items if e.kind == "atun"), None)
    for names, prov in ((("claude", "anthropic"), "anthropic"), (("gpt", "chatgpt", "openai"), "openai"), (("deepseek", "ds"), "deepseek")):
        if t in names:                                  # the one in use, else the first (best) row of that provider
            rows = [e for e in items if e.provider == prov]
            saved = saved_state(cloud_model_key(prov))
            return next((e for e in rows if e.active), None) or next((e for e in rows if e.name == saved), rows[0] if rows else None)
    for prov, known in MODEL_PREFERENCE.items():                 # a model atun knows, by its name
        if t in known:
            return custom_cloud_entry(f"{prov}:{t}")
    head, _, name = t.partition(":")
    if head == "gemini" and name:                                 # gemini:<model>
        return gemini_entry(name)
    if t in GEMINI_FREE:                                          # or the bare model name
        return gemini_entry(t)
    custom = custom_cloud_entry(t)
    if custom is not None:
        return next((e for e in items if e.key == custom.key), custom)
    if t in ("local", "ollama"):
        return next((e for e in items if e.where == "local" and e.active), next((e for e in items if e.where == "local"), None))
    return next((e for e in items if t and t in e.name.lower()), None)


NAMES = {"anthropic": "Claude", "openai": "ChatGPT", "gemini": "Gemini", "deepseek": "DeepSeek"}


def label(e: Entry) -> str:
    """What the list shows for a row: a local model by its name, a provider as 'Provider · model'."""
    if e.provider == "ollama":
        return short(e.name, 34)
    if e.provider == "gemini" and e.key == "gemini":
        return "Gemini · free tier"
    if e.provider in NAMES:
        return f"{NAMES[e.provider]} · {e.name}"
    return "Your server" + (f" · {e.name.split('(')[-1].rstrip(')')}" if "(" in e.name else "")


def note(e: Entry) -> str:
    """One or two words: what the person needs to know about this row."""
    s = e.status.lower()
    if s.startswith("loaded"):
        return "loaded"
    if e.provider == "ollama":
        return ""
    if e.provider == "atun-model":
        return "logged in" if s.startswith("logged in") else "log in"
    return "signed in" if s == SIGNED_IN else "sign in"


def render(items: List[Entry], dot: Callable[[str], str] = lambda s: s, dim: Callable[[str], str] = lambda s: s) -> List[str]:
    """The /model list: numbered, aligned, one line each.   ` 3   Claude · claude-sonnet-5-5      sign in`"""
    width = max(len(label(e)) for e in items) + 2
    lines = []
    for n, e in enumerate(items, 1):
        extra = {"ollama": "this computer", "atun-model": "your server"}.get(e.provider, "")
        tail = note(e) or extra
        lines.append(f"  {n:>2}  {dot('●') if e.active else ' '} {label(e):<{width}}" + (dim(tail) if note(e) == "" else tail))
    return lines


def short(name: str, n: int = 30) -> str:
    """A model name that fits a table cell (the :latest tag and the middle of long names are dropped)."""
    name = name.removesuffix(":latest")
    return name if len(name) <= n else name[: n - 9] + "…" + name[-8:]


def explain(e: Entry) -> str:
    if e.where == "local":
        return (f"{e.name}: runs on your machine ({e.kind}). No quota, no network, nothing leaves the computer. "
                f"Slower than an API model; prompt reading is the bottleneck, so a warm prompt cache matters.")
    if e.kind == "atun":
        return (f"{e.name}: the model runs on your own atun server ({e.status}). Your files, shell and browser stay on this PC; only the conversation "
                f"goes to the server, over HTTPS, with your token. No quota. Picking it checks the login against the server.")
    if e.provider in CLOUD:
        label = CLOUD[e.provider][1]
        return (f"{e.name}: {e.kind}. Runs on {label}'s servers and is billed to your account: your prompts and the file contents the agent reads are "
                f"sent there. Keep private code on a local model (/model local).")
    note = KINDS.get(e.name, ("", ""))[1]
    return (f"{e.name}: Google API, free tier. {e.kind}. Limits: {e.limits}{' · ' + note if note else ''}. atun paces requests to stay inside them, "
            f"alternates models in the pool when one is exhausted, and falls back to your local model when none is usable.")


def release_local(say: Callable[[str], None], url: Optional[str] = None) -> None:
    """Unload every local model so the memory is free (used when leaving the local provider)."""
    url = url or get_settings().ollama_url
    for n in ollama.loaded_names(url):
        say(f"unloaded {n}: memory freed" if ollama.unload(url, n) else f"could not unload {n}")


def activate_local(name: str, say: Callable[[str], None]) -> bool:
    """Make `name` the loaded local model: unload others, reuse if already loaded, else load it."""
    import os
    s = get_settings()
    url = s.ollama_url
    os.environ["ATUN_MODEL"] = name
    for n in ollama.loaded_names(url):
        if n not in (name, f"{name}:latest"):
            ollama.unload(url, n)
            say(f"unloaded {n}")
    return ollama.ensure_ready(say, None)
