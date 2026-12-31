"""Claude, ChatGPT and Gemini next to the local model: clients, per-provider models, key setup, /model rows, startup menu, errors. No network."""
import io
import json
import urllib.error

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from atun.config import canonical_provider, get_settings, save_state_values, saved_state
from atun.core.agent import provider_error_hint
from atun.core.context import ContextGuard
from atun.llm import catalog, factory, setup_provider
from atun.llm.factory import LLMConfigError, get_llm, is_cloud_api, per_call_limit, reply_cap


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_CONFIG_DIR", str(tmp_path / "cfg"))
    for k in ("ATUN_PROVIDER", "ATUN_MODEL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL", "ATUN_MAX_TOKENS", "ATUN_VISION"):
        monkeypatch.delenv(k, raising=False)
    factory.reset_cache()


def use(monkeypatch, provider, **env):
    monkeypatch.setenv("ATUN_PROVIDER", provider)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


# ------------------------------------------------------------------ the clients
def test_claude_client_is_built_with_the_key_the_model_and_a_reply_limit(monkeypatch):
    use(monkeypatch, "claude", ANTHROPIC_API_KEY="sk-ant-test-123456789012")
    assert get_settings().provider == "anthropic" and get_settings().model == "claude-sonnet-5-5"
    llm = get_llm()
    assert type(llm).__name__ == "ChatAnthropic" and llm.model == "claude-sonnet-5-5" and llm.max_tokens == 16384
    assert llm.temperature is None and llm.anthropic_api_key.get_secret_value() == "sk-ant-test-123456789012"
    monkeypatch.setenv("ATUN_MAX_TOKENS", "4000")
    assert get_llm().max_tokens == 4000 and reply_cap() == 4000


def test_claude_without_a_key_says_how_to_fix_it(monkeypatch):
    use(monkeypatch, "anthropic")
    with pytest.raises(LLMConfigError, match="atun setup-provider claude"):
        get_llm()


def test_chatgpt_cloud_needs_a_key_and_never_sends_temperature(monkeypatch):
    use(monkeypatch, "chatgpt", OPENAI_BASE_URL="https://api.openai.com/v1")
    assert get_settings().provider == "openai" and get_settings().model == "gpt-5"
    with pytest.raises(LLMConfigError, match="atun setup-provider openai"):
        get_llm()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-123456789012345")
    llm = get_llm()
    assert type(llm).__name__ == "ChatOpenAI" and llm.model_name == "gpt-5" and llm.temperature is None
    assert str(llm.openai_api_base).startswith("https://api.openai.com") and factory.is_openai_cloud()


def test_an_openai_compatible_local_server_keeps_working_without_a_key(monkeypatch):
    use(monkeypatch, "openai", OPENAI_BASE_URL="http://localhost:1234/v1", ATUN_MODEL="qwen-local")
    llm = get_llm()
    assert llm.model_name == "qwen-local" and llm.temperature == get_settings().temperature and not factory.is_openai_cloud()
    assert not is_cloud_api()


def test_each_provider_has_its_own_model_so_the_local_name_never_reaches_a_cloud_api(monkeypatch):
    save_state_values(provider="ollama", model="qwen3:14b")
    assert get_settings().model == "qwen3:14b"
    use(monkeypatch, "anthropic")
    assert get_settings().model == "claude-sonnet-5-5"                          # not qwen3:14b
    save_state_values(model_anthropic="claude-opus-5-5")
    assert get_settings().model == "claude-opus-5-5"
    monkeypatch.setenv("ATUN_MODEL", "claude-haiku-5-5")
    assert get_settings().model == "claude-haiku-5-5"                            # the environment (and the website's generated config) wins
    monkeypatch.delenv("ATUN_MODEL")
    use(monkeypatch, "ollama")
    assert get_settings().model == "qwen3:14b"                                   # coming back finds the local model again
    assert [canonical_provider(x) for x in ("Claude", "ChatGPT", "gpt", "google", "local", "atun")] == ["anthropic", "openai", "openai", "gemini", "ollama", "atun-model"]


def test_reply_caps_per_call_limits_and_warm_up_follow_the_provider(monkeypatch):
    use(monkeypatch, "anthropic")
    assert reply_cap() == 16384 and per_call_limit(1500) == {"max_tokens": 1500} and is_cloud_api()
    use(monkeypatch, "openai", OPENAI_BASE_URL="https://api.openai.com/v1")
    assert reply_cap() == 0 and per_call_limit(1500) == {} and is_cloud_api()
    use(monkeypatch, "ollama")
    assert per_call_limit(1500) == {"num_predict": 1500} and not is_cloud_api()
    use(monkeypatch, "gemini")
    assert is_cloud_api()


def test_warming_up_a_paid_api_makes_no_request(monkeypatch, tmp_path):
    from atun.core.agent import ProjectAgent
    from atun.runtime.session import Session

    class Boom:
        def bind_tools(self, t):
            raise AssertionError("a paid API must not be called just to warm it")
    use(monkeypatch, "anthropic")
    assert ProjectAgent(Session(root=tmp_path, mode="auto"), llm=Boom()).warm() == 0.0


def test_a_reply_cut_off_by_claude_or_openai_is_recognised():
    from atun.core.loop import AgentLoop

    class L:
        def bind_tools(self, t):
            return self
    loop = AgentLoop(L(), [], "s", budget_tokens=8000)
    assert loop._was_cut_off(AIMessage(content="x", response_metadata={"stop_reason": "max_tokens"}))
    assert loop._was_cut_off(AIMessage(content="x", response_metadata={"finish_reason": "length"}))
    assert not loop._was_cut_off(AIMessage(content="x", response_metadata={"stop_reason": "end_turn"}))


def test_our_conversation_history_becomes_a_valid_request_for_claude_and_openai(monkeypatch):
    """The loop's own habits (a reminder after tool results, nudges as user messages, recovered call ids, a trimmed history) must convert cleanly."""
    history = [HumanMessage(content="fix it"),
               AIMessage(content="reading", tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "call-1", "type": "tool_call"}]),
               ToolMessage(content="x = 1", tool_call_id="call-1", name="read_file"),
               AIMessage(content="", tool_calls=[{"name": "run_tests", "args": {}, "id": "recovered-ab12cd34", "type": "tool_call"}]),
               ToolMessage(content="[exit 1] failed", tool_call_id="recovered-ab12cd34", name="run_tests"),
               HumanMessage(content="[system notice] try something else"),
               HumanMessage(content="[reminder from atun] your task list")]
    msgs = [SystemMessage(content="sys")] + ContextGuard(16000).prepare(history)
    use(monkeypatch, "anthropic", ANTHROPIC_API_KEY="sk-ant-test-123456789012")
    payload = get_llm().bind_tools([]) if False else get_llm()._get_request_payload(msgs)
    roles = [m["role"] for m in payload["messages"]]
    assert roles[0] == "user" and roles[-1] == "user" and all(a != b for a, b in zip(roles, roles[1:], strict=False)), roles       # Claude needs alternating roles
    assert payload["system"] and payload["max_tokens"] == 16384 and "temperature" not in payload
    use(monkeypatch, "openai", OPENAI_BASE_URL="https://api.openai.com/v1", OPENAI_API_KEY="sk-test-123456789012345")
    p2 = get_llm()._get_request_payload(msgs)
    assert [m["role"] for m in p2["messages"]][:3] == ["system", "user", "assistant"] and "temperature" not in p2


# ------------------------------------------------------------------ key setup
def fake(routes):
    def opener(req, timeout=0):
        url, hdr = req.full_url, {k.lower(): v for k, v in req.header_items()}
        for prefix, handler in routes.items():
            if url.startswith(prefix):
                data = handler(hdr)
                if isinstance(data, int):
                    raise urllib.error.HTTPError(url, data, "err", {}, io.BytesIO(b"{}"))
                return io.BytesIO(json.dumps(data).encode())
        raise AssertionError("unexpected " + url)
    return opener


def test_claude_key_is_checked_stored_owner_only_and_makes_claude_the_provider(tmp_path, capsys):
    seen = {}

    def models(h):
        seen.update(h)
        return {"data": [{"id": "claude-haiku-5-5"}, {"id": "claude-opus-5-5"}]} if h.get("x-api-key") == "sk-ant-good-1234567890" else 401
    op = fake({"https://api.anthropic.com/v1/models": models})
    assert setup_provider.run_setup_provider("claude", key="sk-ant-bad-1234567890", opener=op) == 1
    assert saved_state("provider") == "" and "rejected the key" in capsys.readouterr().err
    assert setup_provider.run_setup_provider("claude", key="sk-ant-good-1234567890", opener=op) == 0
    assert seen["anthropic-version"] and saved_state("provider") == "anthropic" and saved_state("model_anthropic") == "claude-opus-5-5"     # the best one this key can use
    from atun.config import keys_file
    assert "ANTHROPIC_API_KEY=sk-ant-good-1234567890" in keys_file().read_text() and oct(keys_file().stat().st_mode)[-3:] == "600"
    out = capsys.readouterr().out
    assert "sent to the provider" in out and "claude-opus-5-5" in out


def test_chatgpt_setup_lists_only_chat_models_and_keeps_the_model_already_chosen(monkeypatch, capsys):
    ids = ["text-embedding-3-small", "whisper-1", "gpt-4.1", "gpt-5-mini", "gpt-5", "gpt-image-1", "o3", "tts-1", "gpt-4o-realtime-preview"]
    op = fake({"https://api.openai.com/v1/models": lambda h: {"data": [{"id": i} for i in ids]} if h.get("authorization") == "Bearer sk-good-123456789012345" else 401})
    assert setup_provider.list_openai_models("sk-good-123456789012345", opener=op) == ["gpt-4.1", "gpt-5", "gpt-5-mini", "o3"]
    save_state_values(model_openai="gpt-5-mini")
    assert setup_provider.run_setup_provider("chatgpt", key="sk-good-123456789012345", opener=op) == 0
    assert saved_state("provider") == "openai" and saved_state("model_openai") == "gpt-5-mini" and saved_state("openai_base_url") == "https://api.openai.com/v1"
    assert setup_provider.run_setup_provider("openai", key="sk-wrong-123456789012345", opener=op) == 1


def test_a_local_openai_compatible_server_needs_no_key(monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:8080/v1")
    op = fake({"http://localhost:8080/v1/models": lambda h: {"data": [{"id": "my-local-model"}]}})
    assert setup_provider.run_setup_provider("openai", opener=op, ask=lambda q: (_ for _ in ()).throw(AssertionError("asked for a key"))) == 0
    assert saved_state("model_openai") == "my-local-model" and "sent to the provider" not in capsys.readouterr().out


def test_pick_model_prefers_what_you_chose_then_the_best_known_then_anything():
    assert setup_provider.pick_model("anthropic", ["claude-haiku-5-5", "claude-sonnet-5-5"]) == "claude-sonnet-5-5"
    assert setup_provider.pick_model("anthropic", ["some-new-model"]) == "some-new-model"
    assert setup_provider.pick_model("openai", []) == "gpt-5"


# ------------------------------------------------------------------ /model rows and the startup menu
def test_model_list_offers_local_claude_chatgpt_gemini_and_your_server(monkeypatch):
    monkeypatch.setattr("atun.llm.catalog.ollama.server_up", lambda url: False)
    monkeypatch.setattr("atun.llm.catalog.ollama.installed_offline", lambda: [("qwen-a", 5_000_000_000)])
    items = catalog.entries()
    providers = {e.provider for e in items}
    assert providers == {"ollama", "atun-model", "gemini", "anthropic", "openai", "deepseek"}
    claude = [e for e in items if e.provider == "anthropic"]
    assert [e.name for e in claude] == ["claude-sonnet-5-5"] and all("needs sign-in" in e.status for e in claude)         # ONE row per provider
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x-1234567890123")
    assert all(e.status == "signed in" for e in catalog.entries() if e.provider == "anthropic")
    items = catalog.entries()
    assert catalog.find("claude", items).name == "claude-sonnet-5-5" and catalog.find("gpt", items).provider == "openai" and catalog.find("chatgpt", items).name == "gpt-5"
    assert catalog.find("claude-opus-5-5", items).name == "claude-opus-5-5" and catalog.find("local", items).name == "qwen-a" and catalog.find("gemini", items).provider == "gemini"
    custom = catalog.find("claude:claude-future-9", items)
    assert custom.provider == "anthropic" and custom.name == "claude-future-9" and "billed to your account" in catalog.explain(custom)
    assert catalog.find("gpt:my-finetune", items).name == "my-finetune"


def test_the_model_in_use_is_listed_even_when_atun_has_no_row_for_it(monkeypatch):
    monkeypatch.setattr("atun.llm.catalog.ollama.server_up", lambda url: False)
    monkeypatch.setattr("atun.llm.catalog.ollama.installed_offline", lambda: [])
    use(monkeypatch, "openai", ATUN_MODEL="gpt-6-preview")
    row = next(e for e in catalog.entries() if e.name == "gpt-6-preview")
    assert row.active and row.provider == "openai"


def test_the_startup_menu_can_pick_claude_and_chatgpt_and_never_leaves_a_local_model_name_behind(monkeypatch):
    from atun.ui import menus
    monkeypatch.setenv("ATUN_MODEL", "qwen3:14b")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x-1234567890123")
    monkeypatch.setattr("builtins.input", lambda *a: "6")                      # option 6: Claude
    assert menus.choose_provider({}) == "anthropic" and menus.os.environ["ATUN_PROVIDER"] == "anthropic" and "ATUN_MODEL" not in menus.os.environ
    assert saved_state("provider") == "anthropic"
    monkeypatch.setattr("builtins.input", lambda *a: "7")                      # option 7: ChatGPT, no key: setup runs and fails -> local
    monkeypatch.setattr("atun.llm.setup_provider.run_setup_provider", lambda *a, **k: 1)
    assert menus.choose_provider({}) == "ollama" and menus.os.environ["ATUN_PROVIDER"] == "ollama"


# ------------------------------------------------------------------ errors, doctor, vision
def test_cloud_errors_come_with_what_to_do():
    assert "atun setup-provider claude" in provider_error_hint("AuthenticationError: invalid x-api-key", "anthropic", "claude-sonnet-5-5")
    assert "atun setup-provider openai" in provider_error_hint("Error code: 401 - Incorrect API key provided", "openai", "gpt-5")
    assert "gpt-9" in provider_error_hint("Error code: 404 - model_not_found", "openai", "gpt-9")
    assert "/model local" in provider_error_hint("RateLimitError 429", "anthropic", "m") and "credit" in provider_error_hint("credit balance is too low", "anthropic", "m")
    assert provider_error_hint("something else", "anthropic", "m") == "" and provider_error_hint("401", "ollama", "m") == ""


def test_doctor_reports_the_key_of_the_provider_in_use(monkeypatch):
    from atun.cli.doctor import check_provider
    use(monkeypatch, "anthropic")
    row = next(r for r in check_provider() if r.name == "claude key")
    assert not row.ok and row.critical and "login claude" in row.hint
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x-1234567890123")
    row = next(r for r in check_provider() if r.name == "claude key")
    assert row.ok and any(r.name == "model in use" for r in check_provider())
    use(monkeypatch, "ollama")
    assert all(r.ok for r in check_provider() if r.name in ("claude key", "openai key"))


def test_claude_and_current_gpt_models_count_as_able_to_see():
    from atun.tools.vision import vision_capable
    assert vision_capable("anthropic", "claude-sonnet-5-5", {}) and vision_capable("openai", "gpt-5", {}) and vision_capable("openai", "gpt-4.1", {})
    assert not vision_capable("ollama", "qwen3:14b", {})


# ------------------------------------------------------------------ every provider can look at an image
IMG = "data:image/png;base64,iVBORw0KGgo="
IMAGE_MSG = HumanMessage(content=[{"type": "text", "text": "what is this?"}, {"type": "image_url", "image_url": {"url": IMG}}])


@pytest.mark.parametrize("provider,model", [("anthropic", "claude-sonnet-5-5"), ("openai", "gpt-5"), ("openai", "gpt-4.1"), ("gemini", "gemini-3.1-flash-lite"),
                                            ("ollama", "qwen3-vl:8b"), ("ollama", "qwen2.5vl:7b"), ("ollama", "atun-qwen3.8"), ("ollama", "gemma3:12b"),
                                            ("atun-model", "atun-qwen3.8")])
def test_these_models_count_as_able_to_see(provider, model):
    from atun.tools.vision import vision_capable
    assert vision_capable(provider, model, {})


@pytest.mark.parametrize("provider,model", [("ollama", "qwen3:14b"), ("ollama", "qwen3-coder:30b"), ("ollama", "hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M")])
def test_text_only_local_models_are_not_claimed_to_see_but_the_switch_overrides(provider, model):
    from atun.tools.vision import vision_capable
    assert not vision_capable(provider, model, {}) and vision_capable(provider, model, {"ATUN_VISION": "1"})


def test_the_image_message_atun_sends_is_understood_by_every_client(monkeypatch):
    from langchain_anthropic import ChatAnthropic
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_ollama import ChatOllama
    from langchain_openai import ChatOpenAI
    claude = ChatAnthropic(model="claude-sonnet-5-5", api_key="k", max_tokens=10)._get_request_payload([IMAGE_MSG])["messages"][0]["content"]
    assert [b["type"] for b in claude] == ["text", "image"] and claude[1]["source"]["media_type"] == "image/png"
    gpt = ChatOpenAI(model="gpt-5", api_key="k")._get_request_payload([IMAGE_MSG])["messages"][0]["content"]
    assert [b["type"] for b in gpt] == ["text", "image_url"] and gpt[1]["image_url"]["url"] == IMG
    qwen = ChatOllama(model="qwen3-vl:8b")._convert_messages_to_ollama_messages([IMAGE_MSG])
    assert len(qwen[0]["images"]) == 1 and "what is this" in qwen[0]["content"]
    gem = ChatGoogleGenerativeAI(model="gemini-3.1-flash-lite", google_api_key="k")
    req = gem._prepare_request([IMAGE_MSG])
    parts = [p for c in req["contents"] for p in c.parts] if isinstance(req, dict) else [p for c in req.contents for p in c.parts]
    assert any(getattr(p, "inline_data", None) and p.inline_data.mime_type == "image/png" for p in parts)


def test_image_read_asks_the_active_model_with_the_picture_for_each_provider(monkeypatch, tmp_path):
    from PIL import Image

    from atun.runtime.session import Session
    from atun.tools.registry import make_tools
    Image.new("RGB", (40, 30), "red").save(tmp_path / "shot.png")
    seen = []

    class Seer:
        def invoke(self, msgs, **kw):
            seen.append(msgs[0].content)
            return AIMessage(content="a red rectangle")
    for provider, model in (("anthropic", "claude-sonnet-5-5"), ("openai", "gpt-5"), ("gemini", "gemini-3.1-flash-lite"), ("ollama", "qwen3-vl:8b")):
        use(monkeypatch, provider, ATUN_MODEL=model)
        sess = Session(root=tmp_path, mode="auto")
        sess.vision_llm = Seer()
        out = {t.name: t for t in make_tools(sess)}["image_read"].invoke({"path": "shot.png", "question": "what colour?"})
        assert "a red rectangle" in out and "40x30px" in out, provider
    assert len(seen) == 4 and all(any(b.get("type") == "image_url" for b in content) for content in seen)
    use(monkeypatch, "ollama", ATUN_MODEL="qwen3:14b")
    sess = Session(root=tmp_path, mode="auto")
    out = {t.name: t for t in make_tools(sess)}["image_read"].invoke({"path": "shot.png"})
    assert "cannot see images" in out and "ATUN_VISION=1" in out                  # said plainly, never a made-up description
