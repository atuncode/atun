"""robots.txt and pacing for page reads."""
import io
import urllib.error

from atun.tools.polite import Politeness


class R(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def opener_for(robots):
    calls = []
    def op(req, timeout):
        calls.append(req.full_url)
        if isinstance(robots, int):
            raise urllib.error.HTTPError(req.full_url, robots, "x", {}, None)
        return R(robots.encode())
    op.calls = calls
    return op


def test_disallowed_page_is_refused_and_allowed_one_is_not():
    p = Politeness(opener_for("User-agent: *\nDisallow: /private\n"), "ua")
    assert "robots.txt" in p.allowed("https://x.org/private/a")
    assert p.allowed("https://x.org/public") is None


def test_robots_is_fetched_once_per_host():
    op = opener_for("User-agent: *\nDisallow:\n")
    p = Politeness(op, "ua")
    p.allowed("https://x.org/a")
    p.allowed("https://x.org/b")
    assert len(op.calls) == 1


def test_missing_robots_allows_but_forbidden_robots_blocks():
    assert Politeness(opener_for(404), "ua").allowed("https://x.org/a") is None
    assert Politeness(opener_for(403), "ua").allowed("https://x.org/a")


def test_unreachable_robots_does_not_block():
    def boom(req, t): raise OSError("down")
    assert Politeness(boom, "ua").allowed("https://x.org/a") is None


def test_override_env(monkeypatch):
    monkeypatch.setenv("ATUN_IGNORE_ROBOTS", "1")
    assert Politeness(opener_for("User-agent: *\nDisallow: /\n"), "ua").allowed("https://x.org/a") is None


def test_same_host_is_paced_and_crawl_delay_is_honoured():
    now = [100.0]
    slept = []
    def sleep(s):
        slept.append(s)
        now[0] += s
    p = Politeness(opener_for("User-agent: *\nCrawl-delay: 3\n"), "ua", clock=lambda: now[0], sleep=sleep)
    p.allowed("https://x.org/a")
    assert p.wait("https://x.org/a") == 0                 # first hit: no wait
    now[0] += 1
    assert abs(p.wait("https://x.org/b") - 2) < 1e-6      # 3 s delay, 1 s passed
    assert p.wait("https://other.org/a") == 0             # other host unaffected


def test_web_tool_refuses_a_disallowed_page(tmp_path):
    from atun.tools.web import Web, research
    w = Web(opener=opener_for("User-agent: *\nDisallow: /\n"), cache=False, check=lambda u: None)
    w.polite = Politeness(w.opener, "ua")
    out = research(w, "https://x.org/page")
    assert out.startswith("error:") and "robots.txt" in out
