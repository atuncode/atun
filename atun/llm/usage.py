"""What atun's DeepSeek requests used and cost, and what is left on the account.

DeepSeek's API reports only the balance (GET /user/balance). The history on platform.deepseek.com/usage needs the browser login, so atun keeps its own:
one line per request (time, model, token counts, estimated cost; never any text). Requests made by other programs with the same key are not in it."""
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from langchain_core.callbacks import BaseCallbackHandler

from atun.config import state_dir

# USD per 1M tokens off-peak (input not cached, input cached, output); peak hours cost double. From api-docs.deepseek.com/quick_start/pricing, 2026-12-31.
PRICES = {"deepseek-flash": (0.15, 0.003, 0.60), "deepseek-v4-pro": (0.66, 0.022, 1.98)}
PEAK_UTC = ((1, 4), (6, 10))                  # weekdays (Chinese public holidays are not taken into account)


def log_file() -> Path:
    return state_dir() / "usage" / "deepseek.jsonl"


def is_peak(ts: float) -> bool:
    t = datetime.fromtimestamp(ts, timezone.utc)
    return t.weekday() < 5 and any(a <= t.hour < b for a, b in PEAK_UTC)


def cost_of(model: str, input_tokens: int, cached: int, output: int, ts: float) -> Optional[float]:
    price = PRICES.get(model)
    if price is None:
        return None
    miss, hit, out = price
    return (max(0, input_tokens - cached) * miss + cached * hit + output * out) / 1e6 * (2 if is_peak(ts) else 1)


def record(model: str, usage: dict, ts: Optional[float] = None) -> None:
    ts = ts or time.time()
    inp, out = int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
    cached = int((usage.get("input_token_details") or {}).get("cache_read") or 0)
    row = {"ts": round(ts), "model": model, "input": inp, "cached": cached, "output": out, "cost": cost_of(model, inp, cached, out, ts)}
    try:
        path = log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:                          # the log must never break a request
        pass


class Recorder(BaseCallbackHandler):
    """Attached to the DeepSeek model, so every request is counted: the agent's steps, side questions, summaries."""

    def __init__(self, model: str):
        self.model = model

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        for generations in response.generations:
            for g in generations:
                usage = getattr(getattr(g, "message", None), "usage_metadata", None)
                if usage:
                    record(self.model, usage)


def rows(since: float = 0.0) -> List[dict]:
    out: List[dict] = []
    try:
        lines = log_file().read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            r = json.loads(line)
            if r["ts"] >= since:
                out.append(r)
        except (ValueError, KeyError, TypeError):      # a half-written line
            continue
    return out


def balance(key: str, url: str, timeout: float = 8.0) -> dict:
    """{"available": bool, "balances": [...]} or {"error": text}. The key goes only to DeepSeek and never into the message."""
    req = urllib.request.Request(url.rstrip("/") + "/user/balance", headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
        return {"available": bool(data.get("is_available")), "balances": list(data.get("balance_infos") or [])}
    except urllib.error.HTTPError as e:
        return {"error": "the API key was refused" if e.code == 401 else f"DeepSeek answered HTTP {e.code}"}
    except (OSError, ValueError, AttributeError) as e:
        return {"error": f"could not reach DeepSeek ({type(e).__name__})"}
