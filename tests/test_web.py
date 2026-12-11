"""web tool: sources parsed from realistic payloads, SSRF/redirect/key safeguards, cache, HTML->text. No network."""
import gzip
import json

import pytest

from atun.runtime.session import Session
from atun.tools.registry import make_tools
from atun.tools.web import UNTRUSTED, Web, check_url, html_to_text, research, scrub

FAKE_KEY = "AIza" + "x" * 35


class Resp:
    def __init__(self, body, gz=False):
        data = body if isinstance(body, bytes) else (json.dumps(body) if not isinstance(body, str) else body).encode()
        self.data = gzip.compress(data) if gz else data
        self.headers = {"Content-Encoding": "gzip"} if gz else {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return self.data


class Fake:
    def __init__(self, routes):
        self.routes, self.urls = routes, []

    def __call__(self, req, timeout):
        self.urls.append(req.full_url)
        for k, v in self.routes.items():
            if k in req.full_url:
                return Resp(v, gz="stackexchange" in k)
        raise OSError("no route " + req.full_url)


SO = {"items": [{"question_id": 1, "title": "KeyError in dict", "score": 12, "answer_count": 3, "is_answered": True,
                 "link": "https://stackoverflow.com/q/1"}]}
SOA = {"items": [{"question_id": 1, "score": 40, "body": "<p>Use <code>.get()</code>:</p><pre>d.get('k')</pre>"}]}
GH = {"items": [{"repository_url": "https://api.github.com/repos/o/r", "state": "open", "title": "Crash on start", "comments": 4,
                 "html_url": "https://github.com/o/r/issues/9", "body": "stack\ntrace here"}]}


@pytest.fixture
def pub():
    return lambda routes: Web(opener=Fake(routes), check=lambda u: None)


def test_stackoverflow_with_top_answer_and_gzip(pub):
    out = research(pub({"stackexchange.com/2.3/search": SO, "stackexchange.com/2.3/questions": SOA}), "KeyError dict", "stackoverflow")
    assert "KeyError in dict" in out and "top answer (score 40)" in out and "d.get('k')" in out and "https://stackoverflow.com/q/1" in out


def test_github_hn_and_ddg(pub):
    w = pub({"api.github.com/search": GH, "hn.algolia.com": {"hits": [{"title": "Rust news", "points": 5, "num_comments": 2, "objectID": "77"}]},
             "duckduckgo.com": '<div class="result results_links web-result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.x.org%2Fa&rut=1">Docs <b>X</b></a><a class="result__snippet" href="#">the snippet</a></div>'})
    assert "[o/r] issue open: Crash on start (4 comments)" in research(w, "crash", "github")
    assert "item?id=77" in research(w, "rust", "hn")
    out = research(w, "docs", "web")
    assert "https://docs.x.org/a" in out and "Docs X" in out and "the snippet" in out and out.startswith("Web results")


def test_github_issue_url_returns_the_comments_not_the_page(pub):
    w = pub({"/issues/9/comments": [{"user": {"login": "bob"}, "body": "try upgrading to 2.1"}],
             "/repos/o/r/issues/9": {"title": "Crash on start", "state": "open", "user": {"login": "amy"}, "body": "it crashes"}})
    out = research(w, "https://github.com/o/r/issues/9")
    assert "Crash on start" in out and "bob" in out and "upgrading to 2.1" in out


def test_one_failing_source_does_not_hide_the_others(pub):
    out = research(pub({"api.github.com/search": GH}), "crash", "auto")
    assert "Crash on start" in out and "stackoverflow: unavailable" in out


def test_html_to_text_keeps_code_and_drops_chrome():
    t = html_to_text("<nav>menu</nav><h1>Title</h1><p>Hello   <b>world</b></p><script>evil()</script><pre>a = 1\n  b = 2</pre>")
    assert "menu" not in t and "evil" not in t and "# Title" in t and "Hello world" in t and "a = 1\n  b = 2" in t


def test_ssrf_is_blocked():
    for u in ("http://127.0.0.1/x", "http://localhost:11434/api", "http://169.254.169.254/latest/meta-data", "http://10.0.0.5/", "file:///etc/passwd", "ftp://a/b"):
        assert check_url(u), u
    assert check_url("http://93.184.216.34/") is None
    with pytest.raises(ValueError, match="not a public"):
        Web(opener=Fake({})).get("http://127.0.0.1:11434/")


def test_dns_rebinding_is_blocked_even_when_check_url_passed_a_public_ip(monkeypatch):
    """check_url() resolves and validates once, early, as a cheap pre-filter — but the real connection used to
    re-resolve the hostname entirely on its own moments later, a second independent DNS lookup. A short-TTL,
    attacker-controlled domain could answer with a public IP for check_url's lookup and with a private/loopback
    IP for the real one. This simulates exactly that: the hostname resolves to a public IP the first time
    (check_url passes it) and to 127.0.0.1 every time after (what the real connection would use) — the pinned
    connector must still refuse, because it does its own validated resolution immediately before connecting,
    not reuse check_url's now-stale answer."""
    import socket as _socket

    from atun.tools.web import _pinned_connect

    real_getaddrinfo = _socket.getaddrinfo
    calls = {"n": 0}

    def rebinding_getaddrinfo(host, *a, **kw):
        if host == "rebind.example":
            calls["n"] += 1
            ip = "93.184.216.34" if calls["n"] == 1 else "127.0.0.1"
            return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", (ip, 0))]
        return real_getaddrinfo(host, *a, **kw)

    monkeypatch.setattr(_socket, "getaddrinfo", rebinding_getaddrinfo)
    assert check_url("http://rebind.example/") is None                            # first lookup: looks public, passes
    with pytest.raises(OSError, match="not a public address"):
        _pinned_connect(("rebind.example", 80))                                   # second (real) lookup: rebound to loopback, refused
    assert calls["n"] == 2                                                        # proves two independent lookups were simulated


def test_keys_are_never_sent_and_results_are_cached():
    fake = Fake({"hn.algolia.com": {"hits": []}})
    w = Web(opener=fake, check=lambda u: None)
    research(w, f"why {FAKE_KEY} fails", "hn")
    research(w, f"why {FAKE_KEY} fails", "hn")
    assert len(fake.urls) == 1 and "AIza" not in fake.urls[0] and "key+removed" in fake.urls[0]
    assert scrub("token ghp_" + "a" * 30) == "token [key removed]"


def test_tool_labels_results_untrusted_and_reports_errors(tmp_path, monkeypatch):
    monkeypatch.setattr("atun.tools.web.check_url", lambda u: None)
    s = Session(root=tmp_path, mode="auto")
    s.web_opener = Fake({"hn.algolia.com": {"hits": [{"title": "T", "objectID": "1"}]}})
    t = {x.name: x for x in make_tools(s)}
    assert t["web"].invoke({"query": "x", "source": "hn"}).startswith(UNTRUSTED)
    assert "unknown source" in t["web"].invoke({"query": "x", "source": "nope"})


GROUNDED = {"candidates": [{"content": {"parts": [{"text": "Use the official AWS Architecture Icons package."}]},
                            "groundingMetadata": {"groundingChunks": [
                                {"web": {"uri": "https://aws.amazon.com/architecture/icons/", "title": "AWS Architecture Icons"}},
                                {"web": {"uri": "https://github.com/awslabs/aws-icons-for-plantuml", "title": "aws-icons-for-plantuml"}}]}}]}


def test_google_search_through_gemini_grounding_works_when_asked_for(monkeypatch):
    from atun.config import config_dir
    from atun.tools.web import google
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "keys.env").write_text("GEMINI_API_KEY=AIza" + "z" * 35 + "\n")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    fake = Fake({"generativelanguage.googleapis.com": GROUNDED, "api.stackexchange.com": {"items": []}, "api.github.com/search": {"items": []}})
    w = Web(opener=fake, check=lambda u: None)
    out = google(w, "aws architecture icons svg")
    assert "AWS Architecture Icons" in out and "https://aws.amazon.com/architecture/icons/" in out and "official AWS" in out
    assert research(w, "aws architecture icons svg", "google").startswith("Google:")
    assert all("AIza" not in u.split("?key=")[0] for u in fake.urls)
    fake.urls.clear()
    research(w, "aws architecture icons svg", "auto")                                  # auto never spends Gemini quota on search
    assert not any("generativelanguage" in u for u in fake.urls)


def test_auto_uses_duckduckgo_and_google_without_a_key_explains_itself(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    w = Web(opener=Fake({"duckduckgo.com": "<html></html>", "api.stackexchange.com": {"items": []}, "api.github.com/search": {"items": []}}), check=lambda u: None)
    assert "Web:" in research(w, "x", "auto") and "no Gemini key" in research(w, "x", "google")


def test_github_folder_listing_gives_real_download_urls_and_404_is_explained(pub):
    items = [{"type": "dir", "path": "dist/Compute", "download_url": None},
             {"type": "file", "path": "dist/aws-icons.puml", "download_url": "https://raw.githubusercontent.com/o/r/main/dist/aws-icons.puml"}]
    out = research(pub({"api.github.com/repos/o/r/contents/dist": items}), "https://github.com/o/r/tree/main/dist")
    assert "dir  dist/Compute" in out and "https://raw.githubusercontent.com/o/r/main/dist/aws-icons.puml" in out

    class Gone(Fake):
        def __call__(self, req, timeout):
            import urllib.error
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
    msg = research(Web(opener=Gone({}), check=lambda u: None), "https://raw.githubusercontent.com/guess/guess/main/x.svg")
    assert "404" in msg and "Do NOT guess URLs" in msg


def test_fetch_file_downloads_svg_checks_content_and_follows_the_write_rules(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    svg = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'

    class Bin(Fake):
        def __call__(self, req, timeout):
            self.urls.append(req.full_url)
            body = svg if req.full_url.endswith(".svg") else b"<!doctype html><html>not a file</html>"
            r = Resp(body)
            r.headers = {"Content-Type": "image/svg+xml" if body is svg else "text/html"}
            return r
    s.web_opener = Bin({})
    import atun.tools.web as webmod
    real = webmod.check_url
    webmod.check_url = lambda u: None
    try:
        t = {x.name: x for x in make_tools(s)}
        assert "downloaded assets/ec2.svg" in t["fetch_file"].invoke({"url": "https://example.org/ec2.svg", "path": "assets/ec2.svg"})
        assert (tmp_path / "assets/ec2.svg").read_bytes() == svg
        assert "REFUSED" in t["fetch_file"].invoke({"url": "https://example.org/ec2.svg", "path": "assets/ec2.svg"})
        assert "did not return an SVG" in t["fetch_file"].invoke({"url": "https://example.org/page", "path": "assets/x.svg"})
        assert "web page" in t["fetch_file"].invoke({"url": "https://example.org/page", "path": "assets/x.png"})
        assert not (tmp_path / "assets/x.svg").exists() and "removed new file" in t["undo_last_edit"].invoke({})
    finally:
        webmod.check_url = real


DDG_PAGE = """<html><body>
<div class="result results_links results_links_deep result--ad"><a class="result__a" href="//duckduckgo.com/y.js?ad_provider=x&u=1">Buy icons now</a></div>
<div class="result results_links results_links_deep web-result"><h2><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Faws.amazon.com%2Farchitecture%2Ficons%2F&rut=abc">AWS <b>Architecture</b> Icons</a></h2>
<a class="result__snippet" href="x">Download the <b>official</b> icon set.</a></div>
<div class="result results_links results_links_deep web-result"><h2><a class="result__a" href="https://example.org/no-snippet">No snippet here</a></h2></div>
<div class="result results_links results_links_deep web-result"><h2><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fgithub.com%2Fawslabs%2Faws-icons-for-plantuml">PlantUML icons</a></h2>
<a class="result__snippet" href="x">Sprites for AWS.</a></div></body></html>"""


def test_duckduckgo_parsing_keeps_every_result_drops_ads_and_does_not_mix_snippets():
    from atun.tools.web import parse_duckduckgo
    out = parse_duckduckgo(DDG_PAGE)
    assert "Buy icons" not in out and "y.js" not in out
    assert "1. AWS Architecture Icons\n   https://aws.amazon.com/architecture/icons/\n   Download the official icon set." in out
    assert "2. No snippet here\n   https://example.org/no-snippet\n3. PlantUML icons" in out                    # no snippet stolen from #3
    assert "https://github.com/awslabs/aws-icons-for-plantuml\n   Sprites for AWS." in out


def test_page_reading_keeps_downloadable_links_resolved_against_the_page():
    html = ('<h1>Icons</h1><p>Get the <a href="/content/dam/icons/Asset-Package.zip">asset package</a> or '
            '<a href="https://x.org/ec2.svg">EC2</a>. <a href="/about">About</a> <img src="img/s3.svg" alt="S3 icon"> <a href="#top">top</a></p>')
    from atun.tools.web import html_to_text
    out = html_to_text(html, base="https://aws.amazon.com/architecture/icons/")
    assert "downloadable files on this page:" in out
    assert "- asset package: https://aws.amazon.com/content/dam/icons/Asset-Package.zip" in out and "- EC2: https://x.org/ec2.svg" in out
    assert "- S3 icon: https://aws.amazon.com/architecture/icons/img/s3.svg" in out and "other links:" in out and "/about" in out and "#top" not in out
    assert html_to_text(html) == html_to_text("<h1>Icons</h1><p>Get the asset package or EC2. About  </p>") or "http" not in html_to_text(html)
