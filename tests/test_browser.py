"""browse / browse_save: formatting, safety and file output with a fake driver (no browser); one real-Chromium test when available."""
import functools
import http.server
import json
import threading

import pytest

from atun.runtime.session import Session
from atun.tools.browser import Options, PlaywrightDriver, Rendered, browser_available
from atun.tools.registry import make_tools

HTML = ('<html><title>Shop</title><body><nav>menu</nav><h1>Prices</h1><ul><li class="p"><a href="/i/1">Tuna</a> $9</li>'
        '<li class="p"><a href="/i/2">Bonito</a> $7</li></ul></body></html>')


class FakeDriver:
    def __init__(self):
        self.calls = []

    def render(self, url, o: Options):
        self.calls.append((url, o))
        r = Rendered(url=url, title="Shop", status=200, html=HTML)
        if o.selector:
            r.items = [{"tag": "a", "text": "Tuna", "href": url + "/i/1", "src": "", "alt": ""},
                       {"tag": "a", "text": "Bonito", "href": url + "/i/2", "src": "", "alt": ""}]
        if o.network:
            r.requests = [{"method": "GET", "url": url + "/api/items", "type": "fetch", "status": 200, "ctype": "application/json", "size": 9, "preview": '[{"id": 1}]'},
                          {"method": "GET", "url": url + "/a.css", "type": "stylesheet", "status": 200, "ctype": "text/css", "size": 1, "preview": ""}]
        if o.shot:
            r.data = b"%PDF-fake" if o.shot == "pdf" else b"\x89PNGfake"
        return r


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("atun.tools.browser.check_url", lambda u: None)
    s = Session(root=tmp_path, mode="auto")
    s.browser_driver = FakeDriver()
    return s, {t.name: t for t in make_tools(s)}


def test_text_links_extract_and_network(env):
    s, t = env
    u = "https://shop.example"
    out = t["browse"].invoke({"url": u})
    assert out.startswith("[web content") and "Prices" in out and "menu" not in out and "Tuna" in out
    assert "/i/1" in t["browse"].invoke({"url": u, "action": "links"})
    ex = t["browse"].invoke({"url": u, "action": "extract", "selector": "li.p a"})
    assert "2 elements" in ex and "Bonito" in ex and s.browser_driver.calls[-1][1].selector == "li.p a"
    net = t["browse"].invoke({"url": u, "action": "network"})
    assert "/api/items" in net and '"id": 1' in net and "stylesheet x1" in net


def test_bad_arguments_and_unsafe_hosts_are_refused(env, monkeypatch):
    s, t = env
    assert "needs a CSS selector" in t["browse"].invoke({"url": "https://x.org", "action": "extract"})
    assert "unknown action" in t["browse"].invoke({"url": "https://x.org", "action": "hack"})
    monkeypatch.setattr("atun.tools.browser.check_url", lambda u: "refused: not a public address")
    out = t["browse"].invoke({"url": "http://169.254.169.254/latest"})
    assert "not a public address" in out and not s.browser_driver.calls


def test_secrets_in_scraped_content_are_scrubbed(env):
    s, t = env
    s.browser_driver.render = lambda url, o: Rendered(url=url, html="<p>token AIza" + "x" * 35 + "</p>")
    assert "AIza" not in t["browse"].invoke({"url": "https://x.org"})


def test_browse_save_formats(env, tmp_path):
    s, t = env
    u = "https://shop.example"
    assert "saved p.pdf" in t["browse_save"].invoke({"url": u, "path": "p.pdf"}) and (tmp_path / "p.pdf").read_bytes().startswith(b"%PDF")
    assert s.browser_driver.calls[-1][1].shot == "pdf"
    t["browse_save"].invoke({"url": u, "path": "p.md"})
    assert "# Shop" in (tmp_path / "p.md").read_text() and "Source: " + u in (tmp_path / "p.md").read_text()
    t["browse_save"].invoke({"url": u, "path": "p.json", "selector": "li.p a"})
    assert json.loads((tmp_path / "p.json").read_text())[0]["text"] == "Tuna"
    t["browse_save"].invoke({"url": u, "path": "p.csv", "selector": "li.p a"})
    assert "Tuna" in (tmp_path / "p.csv").read_text()
    assert "needs a CSS selector" in t["browse_save"].invoke({"url": u, "path": "q.json"})
    assert "REFUSED" in t["browse_save"].invoke({"url": u, "path": "p.md"})
    assert "saved p.md" in t["browse_save"].invoke({"url": u, "path": "p.md", "overwrite": True})


def test_plan_mode_and_manual_decline_do_not_write(env, tmp_path):
    s, t = env
    s.plan_only = True
    assert "plan mode" in t["browse_save"].invoke({"url": "https://x.org", "path": "a.md"})
    s.plan_only = False
    s.mode = "manual"
    s.confirm_edit = lambda *a: False
    assert "DECLINED" in t["browse_save"].invoke({"url": "https://x.org", "path": "a.md"}) and not (tmp_path / "a.md").exists()


def test_missing_playwright_gives_the_install_command(tmp_path, monkeypatch):
    import builtins
    real = builtins.__import__

    def no_pw(name, *a, **k):
        if name.startswith("playwright"):
            raise ImportError(name)
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_pw)
    with pytest.raises(RuntimeError, match="playwright install chromium"):
        PlaywrightDriver().render("https://x.org", Options())


@pytest.mark.skipif(browser_available() is not None, reason="Playwright/Chromium not installed")
def test_real_browser_runs_javascript_blocks_private_hosts_and_sees_api_calls(tmp_path):
    site = tmp_path / "site"
    (site / "api").mkdir(parents=True)
    (site / "index.html").write_text("<ul id=l></ul><script>fetch('/api/items').then(r=>r.json()).then(d=>{l.innerHTML=d.map(i=>'<li class=p>'+i.name+'</li>').join('')})</script>")
    (site / "api" / "items").write_text('[{"name":"Tuna"},{"name":"Bonito"}]')

    class H(http.server.SimpleHTTPRequestHandler):
        def guess_type(self, p):
            return "application/json" if "/api/" in p else super().guess_type(p)
        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(H, directory=str(site)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/index.html"
    try:
        r = PlaywrightDriver(check=lambda u: None).render(url, Options(selector="li.p", network=True))
        assert [i["text"] for i in r.items] == ["Tuna", "Bonito"] and any(q["url"].endswith("/api/items") for q in r.requests)
        with pytest.raises(Exception, match="ERR_FAILED|blocked|Failed"):                 # the default safety check aborts the loopback request
            PlaywrightDriver().render(url, Options())
    finally:
        srv.shutdown()
