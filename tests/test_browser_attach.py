"""atun inside a browser it only attached to (the user's running Chrome): it works in its own tabs and leaves theirs alone. A throwaway
headless Chromium with remote debugging plays the user's browser (skipped when Playwright/Chromium are not installed)."""
import http.server
import json
import subprocess
import sys
import threading
import time
import urllib.request

import pytest

from atun.tools.browser import browser_available

pytestmark = pytest.mark.skipif(browser_available() is not None, reason="Playwright + Chromium not installed")

PAGE = b"""<html><title>P</title><body><a href="/popup" target="_blank">popup</a><p id=o>start</p>
<button id=pop onclick="window.open('/popup', 'w', 'width=400,height=300')">window</button>
<form action="/popup" target="_blank"><input id=q name=q></form>
<script>if (location.pathname === '/later') setTimeout(() => fetch('/data').then(r => r.text()).then(t => document.getElementById('o').textContent = t), 300)</script>
</body></html>"""


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("content-type", "text/html")
        self.end_headers()
        self.wfile.write(b"arrived" if self.path == "/data" else PAGE)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def theirs(tmp_path, site, monkeypatch):
    """The user's browser with one tab open: (profile folder, its tabs as a function)."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        exe = p.chromium.executable_path
    prof = tmp_path / "theirs"
    proc = subprocess.Popen([exe, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={prof}", "--no-first-run", site + "/theirs"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    f = prof / "DevToolsActivePort"
    for _ in range(100):
        if f.exists() and len(f.read_text().split()) == 2:
            break
        time.sleep(0.1)
    port = int(f.read_text().split()[0])

    def tabs():
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
            return sorted(t["url"] for t in json.load(r) if t["type"] == "page")
    from atun.tools import chrome
    monkeypatch.setenv("ATUN_BROWSER_LIVE", "1")
    monkeypatch.delenv("ATUN_BROWSER_CDP", raising=False)
    monkeypatch.delenv("ATUN_BROWSER_PROFILE", raising=False)
    monkeypatch.setattr(chrome, "user_data_dirs", lambda: [prof])
    yield prof, tabs
    proc.terminate()
    proc.wait(10)


@pytest.fixture
def g(theirs):
    from atun.tools.chrome import BrowserSession
    b = BrowserSession(check=lambda u: "blocked" if "/theirs" in u or "/next" in u else None, visible=True)
    yield b
    b.close()


def test_running_chrome_is_found_by_its_port_file_and_a_stale_file_is_ignored(theirs, tmp_path):
    from atun.tools.chrome import live_chrome
    assert live_chrome().startswith("ws://127.0.0.1:")
    (tmp_path / "DevToolsActivePort").write_text("1\n/devtools/browser/gone")
    assert live_chrome([tmp_path]) is None


def test_attached_tool_sees_only_its_own_tabs_and_closes_only_those(theirs, g, site):
    _, tabs = theirs
    g.goto(site + "/mine", cookies=False)
    assert "running Chrome" in g.take_notice() and g.take_notice() == ""
    assert [t[2] for t in g.tabs()] == [site + "/mine"]
    with pytest.raises(ValueError):
        g.switch_tab(2)
    g.close_tab()                                               # its only tab: kept
    g.close()
    time.sleep(0.5)
    assert tabs() == [site + "/theirs"]


def test_their_tab_is_not_filtered_or_held(theirs, g, site):
    _, tabs = theirs
    g.goto(site + "/mine", cookies=False)
    other = g._do(lambda p: next(x for x in g._ctx.pages if x.url.endswith("/theirs")))
    g._do(lambda p: other.evaluate("() => { setTimeout(() => location.href = '/next', 300) }"))
    time.sleep(2)                                               # atun is idle
    assert site + "/next" in tabs() and not g.blocked


def test_own_tab_keeps_loading_while_atun_is_idle(theirs, g, site):
    g.goto(site + "/mine", cookies=False)
    g._do(lambda p: p.evaluate("() => { setTimeout(() => fetch('/data').then(r => r.text()).then(t => document.title = t), 300) }"))
    time.sleep(2)
    with urllib.request.urlopen(g_url(theirs), timeout=5) as r:             # asked over HTTP, so no atun call lets the request through
        assert "arrived" in [t["title"] for t in json.load(r)]


def g_url(theirs):
    port = (theirs[0] / "DevToolsActivePort").read_text().split()[0]
    return f"http://127.0.0.1:{port}/json/list"


def test_link_opening_a_new_tab_is_followed(theirs, g, site):
    g.goto(site + "/mine", cookies=False)
    g.click(selector="a")
    assert [t[2] for t in g.tabs()] == [site + "/mine", site + "/popup"] and g.snapshot()["url"].endswith("/popup")


@pytest.mark.parametrize("how", ["popup window", "enter key"])
def test_popups_and_new_tabs_are_followed_and_closing_them_goes_back(theirs, g, site, how):
    g.goto(site + "/mine", cookies=False)
    if how == "popup window":
        g.click(selector="#pop")
    else:
        g.type("#q", "x", submit=True)
    assert len(g.tabs()) == 2 and "/popup" in g.snapshot()["url"]
    g._do(lambda p: p.close())                                  # a sign-in popup closes itself
    assert g.snapshot()["url"] == site + "/mine"


def test_exit_without_close_leaves_no_atun_tab_behind(theirs, site):
    prof, tabs = theirs
    child = ("import sys; from pathlib import Path; from atun.tools import chrome; chrome.user_data_dirs = lambda: [Path(sys.argv[1])]; "
             "b = chrome.BrowserSession(check=lambda u: None, visible=True); b.goto(sys.argv[2], cookies=False)")
    r = subprocess.run([sys.executable, "-c", child, str(prof), site + "/mine"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    time.sleep(0.5)
    assert tabs() == [site + "/theirs"]
