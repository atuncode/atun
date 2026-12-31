"""A redirect must not take atun's browser anywhere a direct request could not go. Local servers stand in for the two sites."""
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from atun.tools.browser import Options, PlaywrightDriver, browser_available
from atun.tools.web import check_url

pytestmark = pytest.mark.skipif(browser_available() is not None, reason="Playwright + Chromium not installed")


class _Site(BaseHTTPRequestHandler):
    hits: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.hits.append(self.path)
        if self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/secret")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"INTERNAL-SECRET" if self.path == "/secret" else b"hello")


@pytest.fixture
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Site.hits = []
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def _only_127(url):                                      # 127.0.0.1 plays the public site, localhost the internal one
    return "internal" if urllib.parse.urlparse(url).hostname == "localhost" else None


def test_browse_does_not_follow_a_redirect_to_a_blocked_host(site):
    r = PlaywrightDriver(_only_127).render(site + "/redir", Options())
    assert "INTERNAL-SECRET" not in r.html and "/secret" not in _Site.hits


def test_browser_window_does_not_follow_it_either(site, monkeypatch):
    monkeypatch.delenv("ATUN_BROWSER_CDP", raising=False)
    monkeypatch.delenv("ATUN_BROWSER_PROFILE", raising=False)
    from atun.tools.chrome import BrowserSession
    b = BrowserSession(check=_only_127, visible=False)
    try:
        with pytest.raises(ValueError, match="refused"):
            b._do(lambda p: p.goto(site + "/redir"))
        assert "/secret" not in _Site.hits
    finally:
        b.close()


def test_carrier_grade_nat_metadata_address_is_not_public():
    assert check_url("http://100.100.100.200/")
