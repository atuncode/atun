"""Rate limiter for API models: paces requests (per minute), counts input tokens (per minute) and requests per DAY, and keeps the
daily count on disk so every session and every command shares the same budget.

It sleeps just long enough to stay under the limits instead of letting the API reject the call. Daily quotas reset at midnight
Pacific time (that is when Google resets them)."""
import json
import os
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Deque, Optional, Tuple

from atun.config import state_dir
from atun.llm.providers import Limits

WARN_AT = 0.8


class DailyLimitReached(Exception):
    def __init__(self, model: str, used: int, limit: int):
        super().__init__(f"daily limit for {model} reached ({used}/{limit} requests)")
        self.model, self.used, self.limit = model, used, limit


def pacific_day(now: float) -> str:
    try:
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(now, ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    except Exception:  # no tz database: fixed UTC-8 is within an hour of the truth
        return datetime.fromtimestamp(now, timezone(timedelta(hours=-8))).strftime("%Y-%m-%d")


class RateLimiter:
    def __init__(self, model: str, limits: Limits, store: Optional[Path] = None, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, on_wait: Optional[Callable[[float, str], None]] = None,
                 on_warn: Optional[Callable[[str], None]] = None):
        self.model, self.limits = model, limits
        self.store = store if store is not None else Path(os.getenv("ATUN_USAGE_DIR") or state_dir() / "usage") / f"{model.replace('/', '_')}.json"
        self.clock, self.sleep, self.on_wait, self.on_warn = clock, sleep, on_wait, on_warn
        self._req: Deque[float] = deque()
        self._tok: Deque[Tuple[float, int]] = deque()
        self._lock = threading.RLock()
        self._warned = False

    # ------------------------------------------------------------------ daily counter (persistent)
    def _load(self) -> dict:
        day = pacific_day(self.clock())
        try:
            d = json.loads(self.store.read_text())
            if d.get("day") == day:
                return d
        except (OSError, ValueError):
            pass
        return {"day": day, "requests": 0, "tokens_in": 0, "tokens_out": 0}

    def _save(self, d: dict) -> None:
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            self.store.write_text(json.dumps(d))
        except OSError:
            pass                                  # accounting must never break a request

    def shared_cool(self) -> float:
        """Until when ANY atun process asked to leave this model alone (it was overloaded or rate-limited for someone)."""
        with self._lock:
            return float(self._load().get("cool_until", 0.0))

    def set_cool(self, until: float) -> None:
        with self._lock, self._file_lock():
            d = self._load()
            d["cool_until"] = max(float(d.get("cool_until", 0.0)), until)
            self._save(d)

    def usage_today(self) -> dict:
        with self._lock:
            d = self._load()
            return {"requests": d["requests"], "rpd": self.limits.rpd, "left": max(self.limits.rpd - d["requests"], 0),
                    "tokens_in": d["tokens_in"], "tokens_out": d["tokens_out"]}

    def remaining_fraction(self) -> float:
        u = self.usage_today()
        return u["left"] / self.limits.rpd if self.limits.rpd else 0.0

    # ------------------------------------------------------------------ the minute window is shared by every atun process
    @contextmanager
    def _file_lock(self):
        """Serialise read-modify-write of the store across processes (two sessions share one API key and one minute)."""
        try:
            import fcntl
            self.store.parent.mkdir(parents=True, exist_ok=True)
            fh = open(str(self.store) + ".lock", "w")
        except (ImportError, OSError):
            yield
            return
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            finally:
                fh.close()

    def _pull(self, d: dict) -> None:
        """Replace the in-memory window with what every process has sent in the last 60 seconds."""
        now = self.clock()
        self._req = deque(t for t in d.get("req", []) if now - t < 60)
        self._tok = deque((t, n) for t, n in d.get("tok", []) if now - t < 60)

    def _push(self, d: dict) -> None:
        d["req"] = list(self._req)
        d["tok"] = [list(x) for x in self._tok]

    # ------------------------------------------------------------------ pacing
    def _prune(self, now: float) -> None:
        while self._req and now - self._req[0] >= 60:
            self._req.popleft()
        while self._tok and now - self._tok[0][0] >= 60:
            self._tok.popleft()

    def wait_needed(self, est_tokens: int = 0) -> Tuple[float, str]:
        """Seconds to wait before a request may go out, and why (0 when it may go now)."""
        with self._lock:
            now = self.clock()
            self._pull(self._load())
            self._prune(now)
            wait, why = 0.0, ""
            if len(self._req) >= self.limits.rpm:
                w = 60 - (now - self._req[0]) + 0.05
                wait, why = w, f"{self.limits.rpm} requests/minute"
            used = sum(t for _, t in self._tok)
            if est_tokens and used + est_tokens > self.limits.tpm and self._tok:
                over, w = used + est_tokens - self.limits.tpm, 0.0
                for ts, t in self._tok:
                    over -= t
                    w = 60 - (now - ts) + 0.05
                    if over <= 0:
                        break
                if w > wait:
                    wait, why = w, f"{self.limits.tpm:,} tokens/minute"
            return wait, why

    def acquire(self, est_tokens: int = 0) -> float:
        """Block until a request fits the limits; returns the seconds waited. Raises DailyLimitReached when today's budget is gone."""
        waited = 0.0
        while True:
            with self._lock, self._file_lock():
                d = self._load()
                if d["requests"] >= self.limits.rpd:
                    raise DailyLimitReached(self.model, d["requests"], self.limits.rpd)
                wait, why = self.wait_needed(est_tokens)
                if wait <= 0:
                    now = self.clock()
                    self._req.append(now)
                    d["requests"] += 1                      # count at send time: a rejected call still uses quota
                    self._push(d)
                    self._save(d)
                    if not self._warned and d["requests"] >= WARN_AT * self.limits.rpd and self.on_warn:
                        self._warned = True
                        self.on_warn(f"{self.model}: {d['requests']}/{self.limits.rpd} requests used today")
                    return waited
            if self.on_wait and waited == 0:
                self.on_wait(wait, why)                    # announce the wait once, with its full length
            step = min(wait, 5.0)
            self.sleep(step)
            waited += step

    def record(self, tokens_in: int, tokens_out: int) -> None:
        with self._lock, self._file_lock():
            d = self._load()
            self._pull(d)
            self._tok.append((self.clock(), max(tokens_in, 0)))
            d["tokens_in"] += max(tokens_in, 0)
            d["tokens_out"] += max(tokens_out, 0)
            self._push(d)
            self._save(d)
