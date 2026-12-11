"""RoutedChat: one chat-model object in front of several backends (API models with quotas, a local model as the last resort).

What it does for every call:
  * picks the backend with the most daily quota left (two 500/day models alternate, so they act as one 1,000/day pool);
  * paces requests so the API never has to reject them (RateLimiter); waits are reported through `on_wait`;
  * treats 429 (quota), 503 (overloaded), timeouts and connection errors as normal events: cools that backend for the
    delay the API asked for, and tries the next one;
  * falls back to the unlimited local backend only when no API backend is usable soon;
  * counts every request and token for /quota.
Authentication and other genuine errors are raised, never retried."""
import concurrent.futures
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from atun.config import get_settings
from atun.llm.ratelimit import DailyLimitReached, RateLimiter
from atun.llm.tokens import estimate_tokens

MAX_WAIT = 90.0            # longest we will wait for a limited backend before using a fallback / giving up
PROBE_DEADLINE = 12.0     # a backend that recently timed out or was overloaded gets this long to answer, then we move on
SLOW_FACTOR, SLOW_MIN = 3.0, 6.0   # a model answering 3x slower than the fastest peer (and over 6 s) is used only when the others cannot
LATENCY_TTL = 180.0       # a latency reading older than this is forgotten, so a recovered model gets tried again
PREFER_WAIT = 15.0         # a limited backend that is only PACED for less than this still beats a slow fallback


class QuotaExhausted(Exception):
    """Every backend is out of quota or unavailable right now."""


@dataclass
class Backend:
    name: str
    llm: Any
    limiter: Optional[RateLimiter] = None      # None = unlimited (local)
    fallback: bool = False                      # only used when no limited backend is usable soon
    kind: str = "gemini"
    cool_until: float = 0.0
    exhausted: bool = False
    sick: bool = False                          # last failure was an overload/timeout (not a quota): tried after the healthy models
    timeout: Optional[float] = None             # soft deadline for one call (None = wait for the client's own timeout, e.g. the local model)
    latency: Optional[float] = None             # smoothed seconds per call, measured here (not what the provider promises)
    lat_at: float = 0.0                         # when it was last measured (monotonic clock)
    fail_streak: int = 0                        # consecutive failures: drives the exponential backoff
    _bound: Dict[int, Any] = field(default_factory=dict)

    def cooling_until(self) -> float:
        """Local cool-down or the one another session set in the shared store, whichever is later."""
        shared = self.limiter.shared_cool() if self.limiter is not None else 0.0
        return max(self.cool_until, shared)

    def latency_now(self) -> Optional[float]:
        return self.latency if self.latency is not None and time.monotonic() - self.lat_at < LATENCY_TTL else None

    def note_latency(self, seconds: float) -> None:
        old = self.latency_now()
        self.latency, self.lat_at = (seconds if old is None else 0.5 * old + 0.5 * seconds), time.monotonic()

    def deadline(self) -> Optional[float]:
        if self.timeout is None:
            return None
        return min(self.timeout, PROBE_DEADLINE) if self.sick else self.timeout

    def bound(self, tools: Optional[list]):
        if not tools:
            return self.llm
        key = id(tools)
        if key not in self._bound:
            self._bound[key] = self.llm.bind_tools(tools)
        return self._bound[key]


def classify(e: Exception) -> str:
    """rate | overload | timeout | auth | other"""
    s = f"{type(e).__name__} {e}".lower()
    if "429" in s or "resource_exhausted" in s or "quota" in s or "rate limit" in s or "ratelimit" in s:
        return "rate"
    if "503" in s or "unavailable" in s or "overloaded" in s or "high demand" in s or "500" in s or "internal" in s:
        return "overload"
    if "timeout" in s or "timed out" in s or "connection" in s or "temporarily" in s or "504" in s or "deadline" in s or "gateway" in s:
        return "timeout"
    if "401" in s or "403" in s or "api key" in s or "permission" in s or "unauthenticated" in s or "invalid_argument" in s and "key" in s:
        return "auth"
    return "other"


def retry_delay(e: Exception, default: float) -> float:
    m = re.search(r"retry(?: in|delay[\"': ]+)\s*([\d.]+)\s*s", str(e), re.I)
    return min(float(m.group(1)) + 1.0, 120.0) if m else default


def backoff(streak: int, base: float = 15.0, cap: float = 90.0) -> float:
    """Exponential backoff: 15 s, 30 s, 60 s, then 90 s, so an overloaded service is not hammered."""
    return min(base * (2 ** max(streak - 1, 0)), cap)


class RoutedChat:
    def __init__(self, backends: List[Backend], clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.backends = backends
        self.clock, self.sleep = clock, sleep
        self.on_wait: Optional[Callable[[float, str], None]] = None
        self.on_notice: Optional[Callable[[str], None]] = None
        self.last_backend = ""
        self.skipped_local = False
        self.jitter: Callable[[], float] = lambda: random.uniform(0.0, 1.5)     # spreads simultaneous sessions apart; tests set it to 0

    # ------------------------------------------------------------------ the chat-model surface the agent uses
    def bind_tools(self, tools: list, **kw):
        return _Bound(self, tools)

    def invoke(self, messages: list, **kw):
        return self._invoke(messages, None, kw)

    # ------------------------------------------------------------------ routing
    def _notice(self, msg: str) -> None:
        if self.on_notice:
            self.on_notice(msg)

    def _usable_fallbacks(self, est: int) -> List[Backend]:
        budget = self.local_budget()
        out = []
        for b in self.backends:
            if b.exhausted or not (b.fallback or b.limiter is None):
                continue
            if b.kind == "ollama" and est > budget:       # a prompt bigger than the local window crashes the Ollama runner
                self.skipped_local = True
                continue
            out.append(b)
        return out

    def _candidates(self, est: int) -> List[Backend]:
        """Usable backends, best first: limited ones that can go soon (no wait first, then most quota left), then fallbacks.
        With no usable fallback a limited backend is worth waiting for up to MAX_WAIT; with one, only up to PREFER_WAIT."""
        now = self.clock()
        fallbacks = [b for b in self._usable_fallbacks(est) if b.cooling_until() <= now]
        threshold = PREFER_WAIT if fallbacks else MAX_WAIT
        quick = []
        for b in self.backends:
            if b.exhausted or b.cooling_until() > now or b.limiter is None or b.fallback:
                continue
            wait = b.limiter.wait_needed(est)[0]
            if wait <= threshold:
                quick.append((wait > 0, b))
        known = [b.latency_now() for _, b in quick if b.latency_now() is not None]
        fastest = min(known) if known else None                                      # type: ignore[type-var]

        def slow(b: Backend) -> bool:
            lat = b.latency_now()
            return fastest is not None and lat is not None and lat > max(SLOW_MIN, SLOW_FACTOR * fastest)
        # ready first, then healthy before recently failed, then fast before slow, then the most quota left (so equal models alternate)
        quick.sort(key=lambda x: (x[0], x[1].sick, slow(x[1]), -x[1].limiter.remaining_fraction()))     # type: ignore[union-attr]
        return [b for _, b in quick] + fallbacks

    def _soonest(self, est: int) -> Tuple[Optional[float], str]:
        """Seconds until some backend can take a request (cool-down after errors, or its rate limit), and why. (None, '') = never."""
        now = self.clock()
        best: Optional[float] = None
        why = ""
        for b in self.backends:
            if b.exhausted or ((b.fallback or b.limiter is None) and b.kind == "ollama" and est > self.local_budget()):
                continue
            cool = max(b.cooling_until() - now, 0.0)
            lw, lwhy = b.limiter.wait_needed(est) if b.limiter is not None else (0.0, "")
            w = max(cool, lw)
            if best is None or w < best:
                best, why = w, (lwhy if lw >= cool and lwhy else "recovery after errors (the service is busy)")
        return best, why

    @staticmethod
    def local_budget() -> int:
        s = get_settings()
        return int((s.num_ctx - (s.max_tokens or 4096)) * 0.85)

    def _invoke(self, messages: list, tools: Optional[list], kw: dict):
        est = estimate_tokens(messages)
        waited_total, attempts = 0.0, 0
        while True:
            cands = self._candidates(est)
            if not cands:
                w, why = self._soonest(est)
                if w is None:
                    raise QuotaExhausted("the conversation is too long for the local fallback (/compact, then retry), and every API model is out of quota"
                                         if self.skipped_local else "every model is out of quota for today")
                if waited_total + w > MAX_WAIT:
                    raise QuotaExhausted(("the conversation is too long for the local fallback (/compact, then retry), and " if self.skipped_local else "")
                                         + f"every model is busy or at its limit; the next one is free in about {w:.0f}s (try again then)")
                w = max(w, 0.5) + self.jitter()
                if self.on_wait:
                    self.on_wait(w, why)                  # once per wait, not once per second
                self.sleep(w)
                waited_total += w
                continue
            b = cands[0]
            try:
                if b.limiter is not None:
                    b.limiter.on_wait = self.on_wait
                    b.limiter.acquire(est)
                t0 = time.monotonic()
                reply = self._call(b, tools, messages, kw)
                b.note_latency(time.monotonic() - t0)
                if b.limiter is not None:
                    u = getattr(reply, "usage_metadata", None) or {}
                    b.limiter.record(int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0)))
                if b.fallback and self.last_backend != b.name:
                    self._notice(f"using the fallback model {b.name}")
                self.last_backend = b.name
                b.fail_streak, b.sick = 0, False
                return reply
            except DailyLimitReached as e:
                b.exhausted = True
                self._notice(f"{b.name}: daily limit reached ({e.used}/{e.limit}); switching")
            except Exception as e:
                kind = classify(e)
                attempts += 1
                if kind == "auth" or kind == "other":
                    raise
                if attempts > 8:
                    raise QuotaExhausted(f"models keep failing ({kind}): {str(e)[:120]}") from e
                if b.limiter is not None:
                    b.limiter.record(est, 0)              # measured on AI Studio: a 503 still counts its request AND input tokens
                b.fail_streak += 1
                if kind == "timeout":
                    b.note_latency(b.deadline() or 0.0)                  # a call that ran into the deadline counts as that slow
                b.sick = kind in ("timeout", "overload")
                hint = retry_delay(e, 0.0)
                base = backoff(b.fail_streak, 15.0 if kind != "rate" else 30.0)
                delay = (hint if hint and b.fail_streak == 1 else max(hint, base)) + self.jitter()    # obey Google's hint the first time
                b.cool_until = self.clock() + delay
                if b.limiter is not None:
                    b.limiter.set_cool(b.cool_until)               # tell every other atun session on this key
                self._notice(f"{b.name}: {kind} ({str(e)[:80]}); trying another model, retrying it in {delay:.0f}s")

    @staticmethod
    def _call(b: Backend, tools: Optional[list], messages: list, kw: dict):
        """One model call with the backend's soft deadline: a call that is stuck is abandoned (its thread finishes on its own) and the
        router moves on at once instead of waiting for Google's own 504."""
        limit = b.deadline()
        call = lambda: b.bound(tools).invoke(messages, **RoutedChat._translate(b, kw))      # noqa: E731
        if limit is None:
            return call()
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="atun-llm")
        fut = ex.submit(call)
        try:
            return fut.result(timeout=limit)
        except concurrent.futures.TimeoutError:
            raise TimeoutError(f"{b.name} did not answer within {limit:.0f}s (timeout)") from None
        finally:
            ex.shutdown(wait=False)

    @staticmethod
    def _translate(b: Backend, kw: dict) -> dict:
        """Per-call options are provider-specific: keep what the backend understands, drop the rest."""
        if b.kind == "ollama":
            return dict(kw)
        return {k: v for k, v in kw.items() if k not in ("num_predict",)}

    def quota_report(self) -> List[dict]:
        return [{"model": b.name, "kind": b.kind, "fallback": b.fallback, **(b.limiter.usage_today() if b.limiter else {}),
                 "limits": (vars(b.limiter.limits) if b.limiter else None)} for b in self.backends]


class _Bound:
    """What `bind_tools` returns: the same router with the tool list attached."""

    def __init__(self, router: RoutedChat, tools: list):
        self.router, self.tools = router, tools

    def invoke(self, messages: list, **kw):
        return self.router._invoke(messages, self.tools, kw)
