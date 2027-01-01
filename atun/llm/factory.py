"""LLM factory: one switch for every provider (the same idea as a get_llm() in any agent project).

ollama  -> the local model (no pacing, no quota).
gemini  -> a RoutedChat over a POOL of Gemini models, each with its own quota (default: the two Flash Lite models, 500 requests a day
           each), paced and counted, with the local model as the last-resort fallback.
openai  -> ChatGPT (api.openai.com) or any OpenAI-compatible server (LM Studio, llama.cpp, vLLM).
anthropic -> Claude (api.anthropic.com).
deepseek -> DeepSeek (api.deepseek.com), see llm/deepseek.py.
atun-model -> the model on your own atun server (server/): `<url>/ollama` with `Authorization: Bearer <token>`."""
import os
from typing import Optional

from atun.config import get_api_key, get_settings, remote_window, sampling_for, saved_state
from atun.llm.providers import GEMINI_DEFAULT_POOL, get_provider, limits_for


class LLMConfigError(RuntimeError):
    pass


def atun_server() -> tuple:
    """(base URL of the model endpoint, token) of the saved Atun model login; raises LLMConfigError with the fix when it is missing."""
    url = os.getenv("ATUN_REMOTE_URL") or saved_state("remote_url")
    token = get_api_key("ATUN_REMOTE_TOKEN")
    if not url or not token:
        raise LLMConfigError("no Atun model login: run `atun setup-provider atun-model --url https://your-server` (or pick Atun model in the model menu)")
    return url.rstrip("/") + "/ollama", token


CLOUD_REPLY_CAP = 16384          # Claude: the reply limit we ask for (the API requires one); ATUN_MAX_TOKENS=N overrides it
LOCAL_REPLY_CAP = 8192            # local Ollama only: filling its window made the Vulkan runner crash (config._context_budget), so a long reply stops well before that


def reply_cap() -> int:
    """The most tokens one reply of the ACTIVE model may have; 0 = none (your atun server). The loop uses it to tell a reply that was cut off from one that finished."""
    s = get_settings()
    kind = get_provider(s.provider).kind
    if kind in ("anthropic", "deepseek"):
        return s.max_tokens or CLOUD_REPLY_CAP
    if kind == "openai":
        return s.max_tokens or 0                    # the API's own limit for the model: only a "length" finish reason says a reply was cut
    return s.max_tokens or (0 if kind == "atun" else LOCAL_REPLY_CAP)


def model_window() -> int:
    """The context window of the ACTIVE model (0 = unknown / not limited by us): prompt and reply together must fit in it."""
    s = get_settings()
    kind = get_provider(s.provider).kind
    return remote_window() if kind == "atun" else s.num_ctx if kind == "ollama" else 0


def ollama_llm(model: str, base_url: str = "", headers: Optional[dict] = None, num_ctx: int = 0, uncapped: bool = False):
    from langchain_ollama import ChatOllama
    s = get_settings()
    return ChatOllama(
        model=model,
        base_url=base_url or s.ollama_url,
        **sampling_for(model),                          # temperature, top_p, top_k, repeat_penalty: per model (see config.sampling_for)
        num_ctx=num_ctx or s.num_ctx,
        keep_alive=s.keep_alive,
        num_predict=s.max_tokens or (-1 if uncapped else LOCAL_REPLY_CAP),     # your atun server: no cap (-1, the model writes until it is done); local Ollama: a generous cap; ATUN_MAX_TOKENS=N sets either
        client_kwargs={"timeout": s.llm_timeout, **({"headers": headers} if headers else {})},       # and never wait forever on the server
        reasoning=s.think,  # False -> Qwen3 skips <think>, much faster on an iGPU
    )


def openai_base_url() -> str:
    """Where the openai provider talks: OPENAI_BASE_URL (a local OpenAI-compatible server: LM Studio, llama.cpp, vLLM) if you set one, else ChatGPT itself.
    Never a guessed local address: that made an unconfigured ChatGPT look 'signed in' and then fail to connect."""
    return (os.getenv("OPENAI_BASE_URL") or saved_state("openai_base_url") or "https://api.openai.com/v1").rstrip("/")


def is_openai_cloud(url: str = "") -> bool:
    """True for api.openai.com (or the ChatGPT sign-in, which also goes there): a hosted model that rejects settings a local server accepts (temperature on gpt-5)."""
    if not url:
        from atun.llm import chatgpt
        if chatgpt.chatgpt_mode():
            return True
    return "api.openai.com" in (url or openai_base_url())


def per_call_limit(max_tokens: int) -> dict:
    """The keyword that caps ONE reply for the active provider (a focused sub-call): the names differ and an unknown one is an API error."""
    kind = get_provider(get_settings().provider).kind
    if kind in ("anthropic", "deepseek"):
        return {"max_tokens": max_tokens}
    if kind == "openai":
        return {}                                   # newer OpenAI models take max_completion_tokens, local servers max_tokens: not worth guessing, the default is generous
    return {"num_predict": max_tokens}


def cheap_prefix() -> bool:
    """The provider bills a repeated prompt prefix at a small fraction (DeepSeek: 1/50; Claude, with the breakpoints of claude_cache: about 1/20),
    so keeping history unchanged costs less than shortening it. ATUN_KEEP_PREFIX=0 turns it off."""
    return get_provider(get_settings().provider).kind in ("deepseek", "anthropic") and os.getenv("ATUN_KEEP_PREFIX", "1") != "0"


def wire_format():
    """What the ACTIVE provider needs done to the history right before it is sent (None: nothing)."""
    if get_provider(get_settings().provider).kind == "anthropic":
        from atun.llm.claude_cache import for_claude
        return for_claude
    return None


def is_cloud_api() -> bool:
    """A provider that bills per request and has no model to pre-load (Claude, ChatGPT, DeepSeek, Gemini)."""
    kind = get_provider(get_settings().provider).kind
    return kind in ("anthropic", "gemini", "deepseek") or (kind == "openai" and is_openai_cloud())


def gemini_models() -> list:
    raw = os.getenv("ATUN_GEMINI_MODELS") or saved_state("gemini_models")
    models = [m.strip() for m in raw.split(",") if m.strip()] if raw else list(GEMINI_DEFAULT_POOL)
    return models


def gemini_llm(model: str, key: str):
    from langchain_google_genai import ChatGoogleGenerativeAI
    s = get_settings()
    return ChatGoogleGenerativeAI(model=model, google_api_key=key, max_output_tokens=s.max_tokens if s.max_tokens > 0 else 8192,
                                  timeout=s.gemini_timeout + 10, max_retries=0)      # the router does retries and failover


_ROUTERS: dict = {}


def reset_cache() -> None:
    _ROUTERS.clear()


def get_llm(caller: str = ""):
    s = get_settings()
    provider = get_provider(s.provider)
    if provider.kind == "ollama":
        return ollama_llm(s.model)
    if provider.kind == "atun":                    # the model on your own atun server: same chat API, plus the login header
        url, token = atun_server()
        return ollama_llm(s.model, base_url=url, headers={"Authorization": f"Bearer {token}"}, uncapped=True,
                          num_ctx=remote_window())
    if provider.kind == "gemini":
        from atun.llm.ratelimit import RateLimiter
        from atun.llm.router import Backend, RoutedChat
        key = get_api_key(*provider.key_envs)
        if not key:
            raise LLMConfigError("no Gemini API key: run `atun setup-provider gemini` (or set GEMINI_API_KEY)")
        ckey = (tuple(gemini_models()), key, s.fallback, s.model)
        if ckey in _ROUTERS:                          # one router per configuration: its per-minute window and cooldowns persist
            return _ROUTERS[ckey]
        backends = []
        for m in gemini_models():
            lim = limits_for(m)
            backends.append(Backend(m, gemini_llm(m, key), RateLimiter(m, lim) if lim else None, kind="gemini", timeout=s.gemini_timeout))
        if "none" not in s.fallback:                  # the local model is the default last resort; ATUN_FALLBACK=none disables it
            local = next((f.split(":", 1)[1] for f in s.fallback if f.startswith("ollama:")), s.model)
            backends.append(Backend(f"local:{local}", ollama_llm(local), None, fallback=True, kind="ollama"))
        _ROUTERS[ckey] = RoutedChat(backends)
        return _ROUTERS[ckey]
    if provider.kind == "openai":  # ChatGPT, or llama.cpp server, vLLM, LM Studio, ...
        from atun.llm import chatgpt
        if chatgpt.chatgpt_mode():                    # signed in with the ChatGPT account: the plan, not an API key
            if not chatgpt.signed_in():
                raise LLMConfigError("not signed in to ChatGPT: run `atun login chatgpt` (or /login chatgpt), or choose an API key there")
            return chatgpt.plan_llm(s.model, s.llm_timeout)
        from langchain_openai import ChatOpenAI
        url, key = openai_base_url(), get_api_key("OPENAI_API_KEY")
        if key and url.startswith("http://") and not any(h in url for h in ("localhost", "127.0.0.1", "[::1]")):
            raise LLMConfigError(f"refusing to send an API key over plain http to {url}: use an https:// address (or a server on this machine)")
        if is_openai_cloud(url):
            if not key:
                raise LLMConfigError("not signed in to ChatGPT/OpenAI: run `atun login chatgpt` (sign in with your account, or with an API key; `atun setup-provider openai` also works), "
                                     "or set OPENAI_API_KEY. For a local server set OPENAI_BASE_URL.")
            return ChatOpenAI(model=s.model, base_url=url, api_key=key, timeout=s.llm_timeout, max_retries=2, stream_usage=True,
                              **({"max_tokens": s.max_tokens} if s.max_tokens else {}))       # no temperature: current OpenAI models only accept their default
        return ChatOpenAI(model=s.model, base_url=url, api_key=key or "none", temperature=s.temperature, timeout=s.llm_timeout, max_retries=2, stream_usage=True)
    if provider.kind == "deepseek":
        from atun.llm.deepseek import deepseek_llm, think_level
        key = get_api_key(*provider.key_envs)
        if not key:
            raise LLMConfigError("no DeepSeek API key: run `atun setup-provider deepseek` (or set DEEPSEEK_API_KEY)")
        level = think_level(s.think)
        return deepseek_llm(s.model, key, level != "off", s.max_tokens or CLOUD_REPLY_CAP, s.temperature, s.llm_timeout,
                            "" if level in ("off", "on") else level)
    if provider.kind == "anthropic":
        from langchain_anthropic import ChatAnthropic
        key = get_api_key(*provider.key_envs)
        if not key:
            raise LLMConfigError("no Anthropic API key: run `atun setup-provider claude` (or set ANTHROPIC_API_KEY)")
        return ChatAnthropic(model=s.model, api_key=key, max_tokens=s.max_tokens or CLOUD_REPLY_CAP, timeout=s.llm_timeout, max_retries=2)     # default sampling: newer Claude models restrict it
    raise LLMConfigError(f"provider '{provider.name}' is not wired yet (ollama, gemini, openai, anthropic, deepseek and atun-model are)")
