"""Provider catalogue and per-model free-tier limits.

Limits are PER MODEL (each model has its own pool), which is why a router can stack them. The Gemini numbers are what Google AI Studio
showed for this user's free-tier project on 2026-11-25 ("Rate limits by model"); they change, so `limits.json` in the config directory
overrides them: {"gemini-3.1-flash-lite": {"rpm": 15, "tpm": 250000, "rpd": 500}}."""
import json
from dataclasses import dataclass
from typing import Dict, Optional

from atun.config import CLOUD_DEFAULT_MODELS, PROVIDER_ALIASES, config_dir


@dataclass(frozen=True)
class Limits:
    rpm: int            # requests per minute
    tpm: int            # INPUT tokens per minute
    rpd: int            # requests per day (resets at midnight Pacific time)


# AI Studio, free tier, 2026-11-25. Models absent here or at 0 are not available on the free tier.
GEMINI_FREE = {
    "gemini-3.1-flash-lite": Limits(15, 250_000, 500),
    "gemini-3.5-flash-lite": Limits(15, 250_000, 500),
    "gemini-3.8-flash": Limits(5, 250_000, 20),
    "gemini-3.6-flash": Limits(5, 250_000, 20),
    "gemini-3-flash-preview": Limits(5, 250_000, 20),
    "gemma-4-31b-it": Limits(30, 16_000, 14_400),
    "gemma-4-26b-a4b-it": Limits(30, 16_000, 14_400),
}
GEMINI_DEFAULT_POOL = ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite")     # two separate 500/day pools
UNKNOWN_GEMINI = Limits(5, 250_000, 20)                                       # conservative for a model we have no numbers for


@dataclass(frozen=True)
class Provider:
    name: str
    kind: str                    # ollama | gemini | openai | anthropic | atun
    key_envs: tuple = ()
    local: bool = False


PROVIDERS: Dict[str, Provider] = {
    "ollama": Provider("ollama", "ollama", local=True),
    "gemini": Provider("gemini", "gemini", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "openai": Provider("openai", "openai", ("OPENAI_API_KEY",)),
    "anthropic": Provider("anthropic", "anthropic", ("ANTHROPIC_API_KEY",)),
    "deepseek": Provider("deepseek", "deepseek", ("DEEPSEEK_API_KEY",)),
    "atun-model": Provider("atun-model", "atun", ("ATUN_REMOTE_TOKEN",)),            # your own atun server (server/): URL + token, the model runs there
}


# preferred chat models, best first: what `atun setup-provider` picks from the list a key can really use (names change; the key's own list decides)
MODEL_PREFERENCE = {
    "anthropic": ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"),
    "openai": ("gpt-5", "gpt-5-mini", "gpt-4.1"),
    "deepseek": ("deepseek-flash", "deepseek-v4-pro"),
}
OPENAI_URL = "https://api.openai.com/v1"
ANTHROPIC_URL = "https://api.anthropic.com"
assert CLOUD_DEFAULT_MODELS["anthropic"] in MODEL_PREFERENCE["anthropic"] and CLOUD_DEFAULT_MODELS["openai"] in MODEL_PREFERENCE["openai"]


def get_provider(name: str) -> Provider:
    key = PROVIDER_ALIASES.get(name.lower(), name.lower())
    if key not in PROVIDERS:
        raise ValueError(f"Unknown provider '{name}'. Choose: {', '.join(PROVIDERS)}")
    return PROVIDERS[key]


def limits_for(model: str) -> Optional[Limits]:
    """User override first, then the built-in free-tier table; None when the model is not rate-limited here (local)."""
    try:
        o = json.loads((config_dir() / "limits.json").read_text()).get(model)
        if o:
            return Limits(int(o["rpm"]), int(o["tpm"]), int(o["rpd"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return GEMINI_FREE.get(model, UNKNOWN_GEMINI if model.startswith(("gemini", "gemma")) else None)
