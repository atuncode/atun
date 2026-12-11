"""API providers: limits, pacing, the quota-aware router, keys, setup. No network: fakes and a fake clock."""
import json
import re
import stat
import urllib.error

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from atun.config import config_dir, get_api_key, get_settings, keys_file
from atun.core.agent import ProjectAgent
from atun.llm import factory
from atun.llm.providers import Limits, get_provider, limits_for
from atun.llm.ratelimit import DailyLimitReached, RateLimiter, pacific_day
from atun.llm.router import Backend, QuotaExhausted, RoutedChat, classify, retry_delay
from atun.runtime.session import Session


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t, self.slept = t, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


@pytest.fixture
def clk():
    return Clock()


def limiter(clk, rpm=3, tpm=1000, rpd=10, name="m", **kw):
    return RateLimiter(name, Limits(rpm, tpm, rpd), clock=clk, sleep=clk.sleep, **kw)


# ------------------------------------------------------------------ limiter
def test_rpm_pacing_waits_just_long_enough(clk):
    lim = limiter(clk, rpm=3)
    for _ in range(3):
        assert lim.acquire() == 0
    waited = lim.acquire()                                   # the 4th request in the same minute must wait for the window
    assert 59 <= waited <= 66 and sum(clk.slept) == waited


def test_tpm_counts_input_tokens_and_waits(clk):
    lim = limiter(clk, rpm=100, tpm=1000)
    lim.acquire(600)
    lim.record(600, 50)
    assert lim.acquire(300) == 0                             # 900 <= 1000
    lim.record(300, 10)
    assert lim.acquire(300) > 0                              # 1200 > 1000: wait for the first to age out


def test_daily_limit_raises_and_is_shared_through_the_store(clk):
    a = limiter(clk, rpm=100, rpd=2)
    a.acquire(), a.acquire()
    with pytest.raises(DailyLimitReached) as e:
        a.acquire()
    assert e.value.used == 2 and e.value.limit == 2
    b = limiter(clk, rpm=100, rpd=2)                         # another session / command: same store, same budget
    with pytest.raises(DailyLimitReached):
        b.acquire()
    assert b.usage_today()["left"] == 0 and b.remaining_fraction() == 0


def test_the_day_rolls_over_at_midnight_pacific(clk):
    lim = limiter(clk, rpm=100, rpd=1)
    lim.acquire()
    clk.t += 24 * 3600
    assert lim.acquire() == 0 and pacific_day(clk.t) != pacific_day(clk.t - 24 * 3600)


def test_warns_once_at_80_percent_and_failed_calls_can_be_recorded(clk):
    warns = []
    lim = limiter(clk, rpm=100, rpd=10, on_warn=warns.append)
    for _ in range(9):
        lim.acquire()
    assert len(warns) == 1 and "8/10" in warns[0]
    lim.record(500, 0)
    assert lim.usage_today()["tokens_in"] == 500


def test_corrupt_store_never_breaks_a_request(clk, tmp_path):
    f = tmp_path / "u.json"
    f.write_text("{broken")
    lim = RateLimiter("m", Limits(5, 1000, 10), store=f, clock=clk, sleep=clk.sleep)
    assert lim.acquire() == 0


# ------------------------------------------------------------------ providers and config
def test_limits_table_override_and_unknown_models(tmp_path):
    assert limits_for("gemini-3.1-flash-lite") == Limits(15, 250_000, 500)
    assert limits_for("gemma-4-31b-it").rpd == 14_400
    assert limits_for("gemini-9-unknown") == Limits(5, 250_000, 20) and limits_for("llama3") is None
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "limits.json").write_text(json.dumps({"gemini-3.1-flash-lite": {"rpm": 30, "tpm": 1, "rpd": 2}}))
    assert limits_for("gemini-3.1-flash-lite") == Limits(30, 1, 2)
    assert get_provider("google").name == "gemini" and get_provider("claude").name == "anthropic"
    with pytest.raises(ValueError):
        get_provider("nope")


def test_api_key_from_env_then_owner_only_file(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert get_api_key("GEMINI_API_KEY") == ""
    from atun.cli.setup_provider import store_key
    store_key("GEMINI_API_KEY", "file-key")
    store_key("OTHER", "x")
    store_key("GEMINI_API_KEY", "file-key-2")                # replaces, does not duplicate
    assert get_api_key("GEMINI_API_KEY") == "file-key-2" and keys_file().read_text().count("GEMINI_API_KEY") == 1
    assert stat.S_IMODE(keys_file().stat().st_mode) == 0o600
    monkeypatch.setenv("GEMINI_API_KEY", "env-key")
    assert get_api_key("GEMINI_API_KEY") == "env-key"


def test_saved_provider_is_honoured_unless_overridden(monkeypatch):
    monkeypatch.delenv("ATUN_PROVIDER", raising=False)
    assert get_settings().provider == "ollama"
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "state.json").write_text(json.dumps({"provider": "gemini"}))
    assert get_settings().provider == "gemini"
    monkeypatch.setenv("ATUN_PROVIDER", "ollama")
    assert get_settings().provider == "ollama"


# ------------------------------------------------------------------ router
class FakeLLM:
    def __init__(self, name, replies=None):
        self.name, self.replies, self.calls, self.kw = name, list(replies or []), 0, []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        self.calls += 1
        self.kw.append(kw)
        r = self.replies.pop(0) if self.replies else AIMessage(content=f"from {self.name}", usage_metadata={
            "input_tokens": 100, "output_tokens": 10, "total_tokens": 110})
        if isinstance(r, Exception):
            raise r
        return r


def router(clk, *specs, fallback=True):
    backends = []
    for name, llm, lim in specs:
        backends.append(Backend(name, llm, RateLimiter(name, lim, clock=clk, sleep=clk.sleep) if lim else None,
                                fallback=lim is None, kind="gemini" if lim else "ollama"))
    r = RoutedChat(backends, clock=clk, sleep=clk.sleep)
    r.jitter = lambda: 0.0                                   # deterministic waits in tests
    return r


MSGS = [HumanMessage(content="hi")]


def test_two_models_alternate_so_the_daily_quota_stacks(clk):
    a, b = FakeLLM("a"), FakeLLM("b")
    r = router(clk, ("a", a, Limits(100, 10**6, 10)), ("b", b, Limits(100, 10**6, 10)))
    for _ in range(6):
        r.invoke(MSGS)
    assert (a.calls, b.calls) == (3, 3)


def test_failover_when_one_model_hits_its_daily_limit(clk):
    a, b = FakeLLM("a"), FakeLLM("b")
    notes = []
    r = router(clk, ("a", a, Limits(100, 10**6, 1)), ("b", b, Limits(100, 10**6, 5)))
    r.on_notice = notes.append
    for _ in range(4):
        r.invoke(MSGS)
    assert a.calls == 1 and b.calls == 3 and not any("local" in n for n in notes)


def test_a_429_cools_the_model_for_the_delay_google_asked_and_uses_the_next(clk):
    a = FakeLLM("a", [RuntimeError("429 RESOURCE_EXHAUSTED: quota. Please retry in 17.3s.")])
    b = FakeLLM("b")
    r = router(clk, ("a", a, Limits(100, 10**6, 50)), ("b", b, Limits(100, 10**6, 50)))
    assert r.invoke(MSGS).content == "from b" and r.backends[0].cool_until == pytest.approx(clk.t + 18.3, abs=0.1)
    clk.t += 20
    assert {r.invoke(MSGS).content for _ in range(2)} == {"from a", "from b"}      # a is back after its cooldown


def test_a_503_counts_against_the_budget_like_google_does(clk):
    a = FakeLLM("a", [RuntimeError("503 UNAVAILABLE high demand")])
    r = router(clk, ("a", a, Limits(100, 10**6, 50)), ("b", FakeLLM("b"), Limits(100, 10**6, 50)))
    r.invoke([HumanMessage(content="x" * 3500)])
    used = r.backends[0].limiter.usage_today()
    assert used["requests"] == 1 and used["tokens_in"] > 900                         # measured: failed calls still spend quota


def test_local_fallback_only_when_no_api_model_is_usable(clk):
    api, local = FakeLLM("api"), FakeLLM("local")
    r = router(clk, ("api", api, Limits(100, 10**6, 2)), ("local", local, None))
    notes = []
    r.on_notice = notes.append
    assert [r.invoke(MSGS).content for _ in range(4)] == ["from api", "from api", "from local", "from local"]
    assert any("fallback" in n for n in notes)


def test_pacing_beats_fallback_when_the_wait_is_short(clk):
    api, local = FakeLLM("api"), FakeLLM("local")
    r = router(clk, ("api", api, Limits(1, 10**6, 100)), ("local", local, None))
    waits = []
    r.on_wait = lambda s, why: waits.append(why)
    r.invoke(MSGS)
    r.invoke(MSGS)                                           # needs a ~60s wait, longer than PREFER_WAIT: falls back
    assert local.calls == 1
    r2 = router(clk, ("api-b", FakeLLM("api2"), Limits(2, 10**6, 100)), ("local", FakeLLM("l2"), None))
    r2.on_wait = lambda s, why: waits.append(why)
    for _ in range(2):
        r2.invoke(MSGS)
    assert r2.backends[1].llm.calls == 0


def test_auth_errors_are_raised_not_retried(clk):
    a = FakeLLM("a", [RuntimeError("403 API key not valid")])
    r = router(clk, ("a", a, Limits(100, 10**6, 50)), ("local", FakeLLM("l"), None))
    with pytest.raises(RuntimeError, match="API key"):
        r.invoke(MSGS)


def test_everything_cooling_waits_then_gives_up_with_a_clear_error(clk):
    boom = lambda: [RuntimeError("503 overloaded")] * 20          # noqa: E731
    r = router(clk, ("a", FakeLLM("a", boom()), Limits(100, 10**6, 50)), ("b", FakeLLM("b", boom()), Limits(100, 10**6, 50)))
    waits = []
    r.on_wait = lambda s, why: waits.append(why)
    with pytest.raises(QuotaExhausted):
        r.invoke(MSGS)
    assert waits and sum(clk.slept) <= 130


def test_per_call_options_are_translated_per_backend(clk):
    gem, loc = FakeLLM("g"), FakeLLM("l")
    r = router(clk, ("g", gem, Limits(100, 10**6, 1)), ("l", loc, None))
    r.invoke(MSGS, num_predict=50)
    r.invoke(MSGS, num_predict=50)
    assert gem.kw == [{}] and loc.kw == [{"num_predict": 50}]


def test_bind_tools_routes_and_quota_report(clk):
    r = router(clk, ("a", FakeLLM("a"), Limits(15, 250_000, 500)), ("l", FakeLLM("l"), None))
    assert r.bind_tools([object()]).invoke(MSGS).content == "from a"
    rep = r.quota_report()
    assert rep[0]["requests"] == 1 and rep[0]["limits"]["rpd"] == 500 and rep[1]["fallback"] and rep[1]["limits"] is None


@pytest.mark.parametrize("err,kind", [("429 RESOURCE_EXHAUSTED", "rate"), ("503 UNAVAILABLE", "overload"),
                                      ("The read operation timed out", "timeout"),
                                      ("504 DEADLINE_EXCEEDED. Deadline expired before operation could complete.", "timeout"), ("403 permission denied", "auth"),
                                      ("something odd", "other")])
def test_error_classification(err, kind):
    assert classify(RuntimeError(err)) == kind


def test_a_504_deadline_fails_over_to_the_next_model_instead_of_ending_the_turn(clk):
    a = FakeLLM("a", [RuntimeError("504 DEADLINE_EXCEEDED. {'error': {'code': 504, 'message': 'Deadline expired before operation could complete.'}}")])
    b = FakeLLM("b")
    notes = []
    r = router(clk, ("a", a, Limits(100, 10**6, 50)), ("b", b, Limits(100, 10**6, 50)))
    r.on_notice = notes.append
    assert r.invoke(MSGS).content == "from b" and r.backends[0].cool_until > clk.t and any("timeout" in n for n in notes)


def test_a_recently_failed_model_is_tried_last_while_a_healthy_one_is_available(clk):
    a = FakeLLM("a", [RuntimeError("504 DEADLINE_EXCEEDED")])
    b = FakeLLM("b")
    r = router(clk, ("a", a, Limits(100, 10**6, 50)), ("b", b, Limits(100, 10**6, 500)))
    r.invoke(MSGS)
    clk.t += 120                                                   # a's cooldown is over, but it has not proven itself yet
    for _ in range(3):
        r.invoke(MSGS)
    assert a.calls == 1 and b.calls == 4                           # no more 40 s stalls on the sick model


def test_a_stuck_call_is_abandoned_at_the_soft_deadline_and_the_next_model_answers(clk):
    import time as _t

    class Slow(FakeLLM):
        def invoke(self, messages, **kw):
            _t.sleep(0.5)
            return super().invoke(messages, **kw)
    a, b = Slow("a"), FakeLLM("b")
    r = router(clk, ("a", a, Limits(100, 10**6, 50)), ("b", b, Limits(100, 10**6, 500)))
    r.backends[0].timeout = 0.1
    t = _t.time()
    assert r.invoke(MSGS).content == "from b" and _t.time() - t < 0.45 and r.backends[0].sick
    assert r.backends[0].deadline() == 0.1 and Backend("x", None, timeout=60).deadline() == 60
    r.backends[0].sick, r.backends[0].timeout = True, 60
    assert r.backends[0].deadline() == 12.0                       # a recently failed model only gets a short probe


def test_a_model_that_answers_slowly_is_used_only_when_the_fast_one_cannot(clk):
    a, b = FakeLLM("a"), FakeLLM("b")
    r = router(clk, ("a", a, Limits(100, 10**6, 500)), ("b", b, Limits(100, 10**6, 400)))
    r.backends[0].note_latency(14.0)                               # a succeeds but takes 14 s; b takes 0.5 s
    r.backends[1].note_latency(0.5)
    for _ in range(4):
        r.invoke(MSGS)
    assert a.calls == 0 and b.calls == 4                           # healthy but slow is not good enough while a fast one is free
    r.backends[1].exhausted = True
    assert r.invoke(MSGS).content == "from a"                      # ...yet it still serves when it is the only one left
    r.backends[1].exhausted = False
    r.backends[0].lat_at -= 400                                    # an old reading is forgotten: a recovered model is tried again
    r.backends[1].lat_at -= 400
    assert r.backends[0].latency_now() is None and r.backends[1].latency_now() is None
    r.invoke(MSGS)                                                 # both are unknown again, so quota decides (b has less left: a goes first)
    assert a.calls == 2 and r.backends[0].latency_now() is not None


def test_similar_speeds_still_alternate_so_quotas_stack(clk):
    a, b = FakeLLM("a"), FakeLLM("b")
    r = router(clk, ("a", a, Limits(100, 10**6, 10)), ("b", b, Limits(100, 10**6, 10)))
    r.backends[0].note_latency(2.0)
    r.backends[1].note_latency(3.0)
    for _ in range(6):
        r.invoke(MSGS)
    assert (a.calls, b.calls) == (3, 3)


def test_retry_delay_parsing():
    assert retry_delay(RuntimeError("Please retry in 17.3s."), 5) == pytest.approx(18.3)
    assert retry_delay(RuntimeError('{"retryDelay": "30s"}'), 5) == 31.0 and retry_delay(RuntimeError("no hint"), 5) == 5


# ------------------------------------------------------------------ factory and setup
def test_factory_builds_the_gemini_pool_with_a_local_fallback_and_caches_it(monkeypatch):
    monkeypatch.setenv("ATUN_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-test-key")
    factory.reset_cache()
    r = factory.get_llm("t")
    assert [b.name for b in r.backends if not b.fallback] == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
    assert r.backends[-1].fallback and r.backends[-1].name.startswith("local:")
    assert factory.get_llm("t2") is r                                        # the per-minute window must survive between turns
    monkeypatch.setenv("ATUN_FALLBACK", "none")
    factory.reset_cache()
    assert all(not b.fallback for b in factory.get_llm("t").backends)
    monkeypatch.setenv("ATUN_GEMINI_MODELS", "gemma-4-31b-it")
    factory.reset_cache()
    assert [b.name for b in factory.get_llm("t").backends] == ["gemma-4-31b-it"]
    factory.reset_cache()


def test_factory_without_a_key_explains_what_to_do(monkeypatch):
    monkeypatch.setenv("ATUN_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    factory.reset_cache()
    with pytest.raises(factory.LLMConfigError, match="setup-provider gemini"):
        factory.get_llm("t")


class Resp:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, *a):
        return json.dumps(self.body).encode()


def test_setup_provider_validates_stores_and_reports(capsys):
    from atun.cli.setup_provider import run_setup_provider
    models = {"models": [{"name": "models/gemini-3.1-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                         {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                         {"name": "models/embedding-1", "supportedGenerationMethods": ["embedContent"]}]}
    assert run_setup_provider("gemini", key="AIza-xyz", opener=lambda req, timeout: Resp(models)) == 0
    out = capsys.readouterr().out
    assert "key accepted" in out and "gemini-3.1-flash-lite" in out and "500/day" in out.replace(",", "") and "AIza-xyz" not in out
    assert get_api_key("GEMINI_API_KEY") == "AIza-xyz" and json.loads((config_dir() / "state.json").read_text())["provider"] == "gemini"


def test_setup_provider_rejects_a_bad_key_and_stores_nothing(capsys):
    from atun.cli.setup_provider import run_setup_provider

    def deny(req, timeout):
        raise urllib.error.HTTPError("u", 403, "forbidden", {}, None)
    assert run_setup_provider("gemini", key="bad", opener=deny) == 1
    assert "rejected the key" in capsys.readouterr().err and not keys_file().exists()


# ------------------------------------------------------------------ the agent and the REPL
def test_agent_explains_quota_exhaustion_instead_of_a_stack_trace(tmp_path):
    class Dead:
        quota_report = staticmethod(lambda: [])

        def bind_tools(self, t):
            return self

        def invoke(self, m, **kw):
            raise QuotaExhausted("every model is out of quota")
    a = ProjectAgent(Session(root=tmp_path, mode="auto"), llm=Dead())
    out = a.ask("hello")
    assert "/model local" in out and "limit" in out
    assert a.warm() == 0.0                                   # API models: no cache to warm, no wasted request


def test_repl_model_and_quota_commands(tmp_path, monkeypatch, capsys):
    from tests.test_repl import repl as run_repl  # noqa: F401  (ensures the same harness imports)
    it = iter(["/model", "/model gemini", "/quota", "/model local", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    from atun.ui.repl import repl
    assert repl(root=tmp_path, mode="manual", start_model=False, confirm_dir=False) == 0
    out = capsys.readouterr().out
    assert "provider: ollama" in out and "no Gemini key" in out and "Where should the model run?" in out and "Gemini · free tier" in out


def test_repl_quota_lists_each_model(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-test-key")
    monkeypatch.setenv("ATUN_PROVIDER", "gemini")
    factory.reset_cache()
    it = iter(["/quota", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    from atun.ui.repl import repl
    repl(root=tmp_path, mode="manual", start_model=False, confirm_dir=False)
    out = capsys.readouterr().out
    assert "gemini-3.1-flash-lite" in out and "/500 requests today" in out and "fallback, unlimited" in out
    factory.reset_cache()


def test_two_processes_share_the_minute_window_through_the_store(clk, tmp_path):
    f = tmp_path / "shared.json"
    a = RateLimiter("m", Limits(3, 10**6, 100), store=f, clock=clk, sleep=clk.sleep)
    b = RateLimiter("m", Limits(3, 10**6, 100), store=f, clock=clk, sleep=clk.sleep)   # another atun session, same key
    for _ in range(3):
        a.acquire()
    assert b.wait_needed()[0] > 50                                  # b sees a's three requests: it must wait, not get a 429
    waited = b.acquire()
    assert waited >= 55 and a.usage_today()["requests"] == 4
    t = RateLimiter("t", Limits(100, 1000, 100), store=tmp_path / "tok.json", clock=clk, sleep=clk.sleep)
    u = RateLimiter("t", Limits(100, 1000, 100), store=tmp_path / "tok.json", clock=clk, sleep=clk.sleep)
    t.acquire(600), t.record(600, 5)
    assert u.wait_needed(600)[0] > 0                                # tokens are shared too


def test_a_prompt_too_big_for_the_local_window_never_goes_to_the_local_fallback(clk, monkeypatch):
    monkeypatch.setenv("ATUN_NUM_CTX", "4000")
    monkeypatch.setenv("ATUN_MAX_TOKENS", "1000")                  # local budget = 2,550 tokens
    api = FakeLLM("api", [RuntimeError("429 RESOURCE_EXHAUSTED retry in 5s")])
    local = FakeLLM("local")
    r = router(clk, ("api", api, Limits(100, 10**6, 100)), ("local", local, None))
    big = [HumanMessage(content="x" * 20_000)]                     # ~5,700 tokens
    assert r.invoke(big).content == "from api" and local.calls == 0     # waited for the API (after its cooldown), local untouched
    assert r.invoke(MSGS).content in ("from api", "from local")
    dead = router(clk, ("api2", FakeLLM("a", [RuntimeError("503 overloaded")] * 30), Limits(100, 10**6, 100)), ("local", FakeLLM("l"), None))
    with pytest.raises(QuotaExhausted, match="too long for the local fallback"):
        dead.invoke(big)


# ---------------------------------------------------------------- request management under pressure
def test_waiting_is_one_real_wait_not_a_spam_of_one_second_sleeps(clk):
    """Both models paced for ~40 s and no usable fallback: one announced wait, then the request goes out."""
    a, b = FakeLLM("a"), FakeLLM("b")
    r = router(clk, ("a", a, Limits(1, 10**6, 100)), ("b", b, Limits(1, 10**6, 100)))
    r.invoke(MSGS), r.invoke(MSGS)                                    # one request each: both now wait ~60 s for their minute
    waits = []
    r.on_wait = lambda s, why: waits.append((round(s), why))
    clk.slept.clear()
    assert r.invoke(MSGS).content in ("from a", "from b")
    assert len(waits) == 1 and 50 <= waits[0][0] <= 62 and "requests/minute" in waits[0][1]       # announced once, with the real length
    assert max(clk.slept) >= 5 and len(clk.slept) <= 15                                            # 5 s steps inside the limiter, never 1 s spam


def test_cooling_models_wait_once_for_the_soonest_one(clk):
    a = FakeLLM("a", [RuntimeError("503 UNAVAILABLE high demand")])
    b = FakeLLM("b", [RuntimeError("503 UNAVAILABLE high demand")])
    r = router(clk, ("a", a, Limits(100, 10**6, 100)), ("b", b, Limits(100, 10**6, 100)))
    waits = []
    r.on_wait = lambda s, why: waits.append((round(s), why))
    assert r.invoke(MSGS).content in ("from a", "from b")             # both fail once (cooling 15 s), then one is retried
    assert len(waits) == 1 and waits[0][0] == 15 and "busy" in waits[0][1]
    assert clk.slept == [15.0]


def test_repeated_overload_backs_off_exponentially_and_success_resets_it(clk):
    only = FakeLLM("a", [RuntimeError("503 overloaded")] * 2)
    r = router(clk, ("a", only, Limits(100, 10**6, 100)))
    delays = []
    r.on_notice = lambda m: delays.append(int(re.search(r"retrying it in (\d+)s", m).group(1)))
    assert r.invoke(MSGS).content == "from a"
    assert delays == [15, 30]                                          # not a fixed 20 s hammering
    assert r.backends[0].fail_streak == 0                              # a success forgives the past
    only.replies = [RuntimeError("503 overloaded")]
    r.invoke(MSGS)
    assert delays[-1] == 15                                            # the streak started over


def test_a_service_that_stays_down_ends_the_turn_with_a_clear_message_within_the_wait_budget(clk):
    r = router(clk, ("a", FakeLLM("a", [RuntimeError("503 overloaded")] * 10), Limits(100, 10**6, 100)))
    with pytest.raises(QuotaExhausted, match="every model is busy or at its limit"):
        r.invoke(MSGS)
    assert sum(clk.slept) <= 90                                        # 15 + 30 waited, the next 60 s would exceed the budget


def test_a_google_retry_hint_is_obeyed_first_then_backoff_takes_over(clk):
    a = FakeLLM("a", [RuntimeError("429 RESOURCE_EXHAUSTED. Please retry in 7.2s."), RuntimeError("429 RESOURCE_EXHAUSTED. Please retry in 7.2s.")])
    r = router(clk, ("a", a, Limits(100, 10**6, 100)))
    delays = []
    r.on_notice = lambda m: delays.append(int(re.search(r"retrying it in (\d+)s", m).group(1)))
    r.invoke(MSGS)
    assert delays == [8, 60]                                           # 8 s as asked, then the rate-limit backoff (30 s x 2)


def test_giving_up_is_quick_and_honest_when_the_wait_exceeds_the_limit(clk):
    a = FakeLLM("a")
    r = router(clk, ("a", a, Limits(1, 10**6, 100)))
    r.invoke(MSGS)
    r.backends[0].cool_until = clk.t + 300                             # the service asked for 5 minutes
    clk.slept.clear()
    with pytest.raises(QuotaExhausted, match=r"free in about 300s"):
        r.invoke(MSGS)
    assert clk.slept == []                                             # it did not sit and burn 90 s first


def test_the_limiter_announces_a_wait_once(clk):
    seen = []
    lim = limiter(clk, rpm=1, on_wait=lambda s, why: seen.append(round(s)))
    lim.acquire()
    lim.acquire()
    assert len(seen) == 1 and 55 <= seen[0] <= 62


def test_large_prompts_wait_for_the_api_instead_of_crashing_local_and_never_loop_forever(clk, monkeypatch):
    monkeypatch.setenv("ATUN_NUM_CTX", "4000")
    monkeypatch.setenv("ATUN_MAX_TOKENS", "1000")
    local = FakeLLM("local")
    r = router(clk, ("api", FakeLLM("api", [RuntimeError("503 overloaded")] * 40), Limits(100, 10**6, 100)), ("local", local, None))
    with pytest.raises(QuotaExhausted):
        r.invoke([HumanMessage(content="x" * 20_000)])                 # too big for local; the API keeps failing
    assert local.calls == 0 and sum(clk.slept) <= 130


def test_a_cooldown_set_by_one_session_is_respected_by_another(clk, tmp_path):
    store = tmp_path / "shared.json"

    def session(llm):
        lim = RateLimiter("m", Limits(100, 10**6, 100), store=store, clock=clk, sleep=clk.sleep)
        r = RoutedChat([Backend("m", llm, lim, kind="gemini")], clock=clk, sleep=clk.sleep)
        r.jitter = lambda: 0.0
        return r
    one, two = session(FakeLLM("one", [RuntimeError("503 UNAVAILABLE high demand")])), session(FakeLLM("two"))
    one.invoke(MSGS)                                              # session one hits the 503: the model is cooled for 15 s for EVERYONE
    assert clk.slept == [15.0]
    one.backends[0].limiter.set_cool(clk.t + 20)                  # ...and again later: another overload seen by session one
    waits = []
    two.on_wait = lambda sec, why: waits.append(round(sec))
    two.invoke(MSGS)                                              # session two never touched the API during those 20 s
    assert waits == [20] and two.backends[0].llm.calls == 1 and clk.slept[-1] == 20.0
