import io
import json
import re
import time
import urllib.error
from datetime import datetime, timezone

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from atun.llm import usage
from atun.llm.deepseek import deepseek_llm
from atun.ui import usage_view
from atun.ui.lineedit import KeyParser

SATURDAY = datetime(2026, 12, 26, 2, tzinfo=timezone.utc).timestamp()
PEAK = datetime(2026, 12, 28, 2, tzinfo=timezone.utc).timestamp()          # a Monday, 02:00 UTC
USE = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "total_tokens": 2_000_000, "input_token_details": {"cache_read": 500_000}}


def plain(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_cost_counts_the_cache_and_peak_hours():
    base = usage.cost_of("deepseek-flash", 1_000_000, 500_000, 1_000_000, SATURDAY)
    assert round(base, 4) == 0.6765
    assert usage.cost_of("deepseek-flash", 1_000_000, 500_000, 1_000_000, PEAK) == 2 * base
    assert usage.cost_of("unknown", 1, 0, 1, PEAK) is None


def test_every_request_of_the_model_is_logged_without_any_text(monkeypatch, tmp_path):
    monkeypatch.setenv("ATUN_STATE_DIR", str(tmp_path))
    llm = deepseek_llm("deepseek-flash", "k", False, 100, 0.1, 5)
    fake = GenericFakeChatModel(messages=iter([AIMessage(content="secret words", usage_metadata=USE)]), callbacks=llm.callbacks)
    fake.invoke("private question")
    (row,) = usage.rows()
    assert (row["model"], row["input"], row["cached"], row["output"]) == ("deepseek-flash", 1_000_000, 500_000, 1_000_000)
    assert "secret" not in usage.log_file().read_text() and "private" not in usage.log_file().read_text()


def test_the_screen_shows_balance_totals_and_graphs_at_any_width(monkeypatch, tmp_path):
    monkeypatch.setenv("ATUN_STATE_DIR", str(tmp_path))
    now = time.time()
    usage.record("deepseek-flash", USE, now)
    usage.record("deepseek-v4-pro", USE, now - 2 * 86400)
    usage.log_file().open("a").write("{half\n")
    balance = {"available": True, "balances": [{"currency": "USD", "total_balance": "9.50", "topped_up_balance": "9.00", "granted_balance": "0.50"}]}
    for width in (60, 140):
        text = plain(usage_view.render(usage.rows(), balance, 7, width, now))
        assert "balance 9.50 USD" in text and "topped up 9.00" in text and "cost per day" in text and "tokens per day" in text
        assert "v4-pro" in text and "50% cached" in text and "█" in text
        graphs = text[text.index("cost per day"):text.index("by model")]
        assert max(len(ln) for ln in graphs.splitlines()) <= max(width, 62)
    screen, top = usage_view.frame(usage.rows(), balance, 7, 40, 10, 999)
    assert screen.count("\r\n") == 9 and top > 0 and all(len(plain(ln)) <= 39 for ln in screen.split("\r\n"))


def test_balance_asks_deepseek_and_hides_the_key_on_failure(monkeypatch):
    seen = {}

    def ok(req, timeout):
        seen["url"], seen["auth"] = req.full_url, req.headers["Authorization"]
        return io.BytesIO(json.dumps({"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "1.00"}]}).encode())
    monkeypatch.setattr("urllib.request.urlopen", ok)
    assert usage.balance("sk-x", "https://api.deepseek.com")["balances"][0]["total_balance"] == "1.00"
    assert seen == {"url": "https://api.deepseek.com/user/balance", "auth": "Bearer sk-x"}

    def refused(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "sk-x", {}, None)
    monkeypatch.setattr("urllib.request.urlopen", refused)
    assert usage.balance("sk-x", "https://api.deepseek.com") == {"error": "the API key was refused"}


def test_ctrl_tab_changes_mode_where_the_terminal_sends_it():
    assert KeyParser().feed(b"\x1b[27;5;9~\x1b[9;5u\x15") == [("key", "shift-tab"), ("key", "shift-tab"), ("key", "ctrl-u")]
