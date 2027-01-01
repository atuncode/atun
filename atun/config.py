import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


DEFAULT_MODEL = "hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M"
PROVIDER_ALIASES = {"google": "gemini", "claude": "anthropic", "chatgpt": "openai", "gpt": "openai", "atun": "atun-model", "atun_model": "atun-model",
                    "remote": "atun-model", "atun-mcp": "atun-model", "local": "ollama", "deep-seek": "deepseek", "ds": "deepseek"}
CLOUD_DEFAULT_MODELS = {"anthropic": "claude-sonnet-5-5", "openai": "gpt-5", "deepseek": "deepseek-flash"}        # what a cloud provider uses until the user picks another model


def canonical_provider(name: str) -> str:
    n = (name or "ollama").strip().lower()
    return PROVIDER_ALIASES.get(n, n)


def saved_state(key: str) -> str:
    """A value remembered from the startup menu / `atun setup-model` / `atun setup-provider`, so every command agrees."""
    try:
        return str(json.loads((config_dir() / "state.json").read_text()).get(key, ""))
    except (OSError, ValueError, AttributeError):
        return ""


def save_state_values(**kv) -> None:
    """Remember values in state.json (merged with what is there)."""
    f = config_dir() / "state.json"
    try:
        try:
            cur = json.loads(f.read_text())
        except (OSError, ValueError):
            cur = {}
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({**cur, **kv}, indent=2))
    except OSError:
        pass


def saved_model() -> str:
    return saved_state("model")


def cloud_model_key(provider: str) -> str:
    return f"model_{canonical_provider(provider)}"


def _resolve_model() -> str:
    """ATUN_MODEL wins. A cloud provider has its OWN saved model (so picking Claude never sends the saved local model's name to Anthropic, and going
    back to local finds the local model again); the local and atun-server providers use the saved/default local model."""
    env = os.getenv("ATUN_MODEL")
    if env:
        return env
    prov = canonical_provider(os.getenv("ATUN_PROVIDER") or saved_state("provider") or "ollama")
    if prov in CLOUD_DEFAULT_MODELS:
        return saved_state(cloud_model_key(prov)) or CLOUD_DEFAULT_MODELS[prov]
    return saved_model() or _default_model()


def _default_model() -> str:
    """The model to run when the user chose none: the recommended one for an NVIDIA GPU, else the small default (Radeon iGPU setups
    keep the model they saved, which wins before this is reached)."""
    from atun import gpu
    p = gpu.profile()
    return p.model if p else DEFAULT_MODEL


def _default_ctx() -> int:
    from atun import gpu
    return gpu.default_ctx()


def keys_file() -> Path:
    return config_dir() / "keys.env"


def get_api_key(*names: str) -> str:
    """An API key from the environment, else from <config dir>/keys.env (KEY=VALUE lines, kept owner-only)."""
    for n in names:
        if os.getenv(n):
            return os.getenv(n, "")
    try:
        for line in keys_file().read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() in names and v.strip():
                return v.strip().strip("'\"")
    except OSError:
        pass
    return ""


def sampling_for(model: str) -> dict:
    """Sampling options for a local model. Qwen3-Coder is run the way its model card recommends (temperature 0.7, top_p 0.8, top_k 20, repetition
    penalty 1.05): at a low temperature with no penalty it falls into repetition loops on long repetitive text (ASCII drawings, tables), and
    Ollama then aborts the reply ("token repeat limit reached"). Environment variables win: ATUN_TEMPERATURE, ATUN_TOP_P, ATUN_TOP_K, ATUN_REPEAT_PENALTY."""
    name = (model or "").lower()
    coder = "qwen3-coder" in name
    qwen = "qwen3" in name                       # any Qwen3.x, including the atun server's atun-qwen3.8: low temperature + no penalty = endless repetition

    def env(name_: str, coder_value: float, qwen_value: float, cast=float):
        raw = os.getenv(name_)
        return cast(raw) if raw else (coder_value if coder else qwen_value if qwen else None)
    out = {"temperature": float(os.getenv("ATUN_TEMPERATURE") or (0.7 if coder else 0.6 if qwen else 0.1)),
           "top_p": env("ATUN_TOP_P", 0.8, 0.95), "top_k": env("ATUN_TOP_K", 20, 20, int), "repeat_penalty": env("ATUN_REPEAT_PENALTY", 1.05, 1.05)}
    return {k: v for k, v in out.items() if v is not None}


def _context_budget() -> int:
    """How much conversation we allow before compacting. Local models: the window minus room for the reply, minus 15% for our
    token estimate being low. Filling Ollama's window triggers its KV-cache shift, which crashed the Vulkan runner
    ("free(): chunks in smallbin corrupted", seen 2026-11-25)."""
    env = os.getenv("ATUN_CONTEXT_TOKENS")
    if env:
        return int(env)
    if canonical_provider(os.getenv("ATUN_PROVIDER", saved_state("provider") or "ollama")) in ("ollama", "local-openai"):
        ctx, reply = int(os.getenv("ATUN_NUM_CTX") or _default_ctx()), int(os.getenv("ATUN_MAX_TOKENS", "4096"))
        return int((ctx - reply) * 0.85)
    if canonical_provider(os.getenv("ATUN_PROVIDER", saved_state("provider") or "ollama")) == "atun-model":
        ctx = remote_window()                                  # your own server: its window (32k), NOT the 100k of a cloud API: Ollama silently drops what does not fit
        reply = int(os.getenv("ATUN_MAX_TOKENS") or 8192)         # the server caps a reply at ATUN_MAX_PREDICT (8192): leave room for exactly that
        return int((ctx - reply) * 0.85)
    if canonical_provider(os.getenv("ATUN_PROVIDER", saved_state("provider") or "ollama")) == "deepseek":
        return 1_000_000                                        # both its models take 1,048,576 tokens; cached input costs about 1/50
    return 100000


def remote_window() -> int:
    """The context window of the atun server's model (what the client asks for; the server may allow less)."""
    try:
        return int(os.getenv("ATUN_REMOTE_NUM_CTX") or saved_state("remote_num_ctx") or 32768)
    except (TypeError, ValueError):
        return 32768


@dataclass(frozen=True)
class Settings:
    provider: str = field(default_factory=lambda: canonical_provider(os.getenv("ATUN_PROVIDER") or saved_state("provider") or "ollama"))
    model: str = field(default_factory=lambda: _resolve_model())
    ollama_url: str = field(default_factory=lambda: os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"))
    num_ctx: int = field(default_factory=lambda: int(os.getenv("ATUN_NUM_CTX") or _default_ctx()))
    temperature: float = field(default_factory=lambda: float(os.getenv("ATUN_TEMPERATURE", "0.1")))
    think: bool = field(default_factory=lambda: _bool("ATUN_THINK", False))
    max_attempts: int = field(default_factory=lambda: int(os.getenv("ATUN_MAX_ATTEMPTS", "4")))
    run_timeout: int = field(default_factory=lambda: int(os.getenv("ATUN_RUN_TIMEOUT", "60")))
    mem_limit_mb: int = field(default_factory=lambda: int(os.getenv("ATUN_MEM_LIMIT_MB", "2048")))
    verify: str = field(default_factory=lambda: os.getenv("ATUN_VERIFY", "fast").lower())      # off | fast | full: checks run by code after a turn that changed code
    answer_contract: bool = field(default_factory=lambda: _bool("ATUN_ANSWER_CONTRACT", True))     # advice/pushback turns get a reminder to propose, not edit (core/contract.py)
    shell_timeout: int = field(default_factory=lambda: int(os.getenv("ATUN_SHELL_TIMEOUT", "120")))
    keep_alive: str = field(default_factory=lambda: os.getenv("ATUN_KEEP_ALIVE", "1h"))
    context_tokens: int = field(default_factory=lambda: _context_budget())
    max_tokens: int = field(default_factory=lambda: max(0, int(os.getenv("ATUN_MAX_TOKENS") or 0)))        # 0 = no cap on a reply (your own model); a number caps it
    llm_timeout: int = field(default_factory=lambda: int(os.getenv("ATUN_LLM_TIMEOUT", "300")))
    gemini_timeout: int = field(default_factory=lambda: int(os.getenv("ATUN_GEMINI_TIMEOUT", "25")))     # a stuck API call is abandoned (and another model tried) after this many seconds
    turn_timeout: int = field(default_factory=lambda: int(os.getenv("ATUN_TURN_TIMEOUT", "3600")))
    jail: str = field(default_factory=lambda: os.getenv("ATUN_JAIL", "paths").lower())            # off | paths | bwrap
    require_read: bool = field(default_factory=lambda: _bool("ATUN_REQUIRE_READ", True))      # read-before-edit
    jail_network: bool = field(default_factory=lambda: _bool("ATUN_JAIL_NETWORK", True))
    jail_binds: tuple = field(default_factory=lambda: tuple(x.strip() for x in os.getenv("ATUN_JAIL_BINDS", "").split(",") if x.strip()))
    fallback: tuple = field(default_factory=lambda: tuple(x.strip() for x in os.getenv("ATUN_FALLBACK", "").split(",") if x.strip()))
    no_network: bool = field(default_factory=lambda: _bool("ATUN_NO_NETWORK", False))
    workspace: Path = field(default_factory=lambda: Path(os.getenv("ATUN_WORKSPACE", "./workspace")).expanduser().resolve())


def get_settings() -> Settings:
    return Settings()


def display_usable(run=None) -> bool:
    """Linux: can a window really be opened? A server often has DISPLAY set (left over, or another user's screen) that this user may not
    use. Asked in a child process, which also swallows what the X library prints. True when it cannot be checked."""
    if os.getenv("WAYLAND_DISPLAY"):
        return True
    if not os.getenv("DISPLAY"):
        return False
    probe = ("import ctypes, ctypes.util, sys\n"
             "n = ctypes.util.find_library('X11')\n"
             "if n:\n"
             "    x = ctypes.CDLL(n); x.XOpenDisplay.restype = ctypes.c_void_p\n"
             "    sys.exit(0 if x.XOpenDisplay(None) else 3)\n")
    try:
        return (run or subprocess.run)([sys.executable, "-I", "-c", probe], capture_output=True, timeout=5).returncode != 3
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        return True


# ---- filesystem locations (overridable for tests and managed deployments)
def config_dir() -> Path:
    return Path(os.getenv("ATUN_CONFIG_DIR") or Path.home() / ".config" / "atun")


def atun_home() -> Path:
    """~/.atun: where the user's own skills (and their trust record) live. ATUN_HOME overrides (tests, portable setups)."""
    return Path(os.getenv("ATUN_HOME") or Path.home() / ".atun")


def state_dir() -> Path:
    return Path(os.getenv("ATUN_STATE_DIR") or Path.home() / ".local" / "state" / "atun")


def managed_dir() -> Path:
    env = os.getenv("ATUN_MANAGED_DIR")
    if env:
        return Path(env)
    if sys.platform == "win32":
        return Path(os.getenv("ProgramData", r"C:\ProgramData")) / "atun"
    if sys.platform == "darwin":
        return Path("/Library/Application Support/atun")
    return Path("/etc/atun")
