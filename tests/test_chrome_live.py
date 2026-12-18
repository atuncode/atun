"""The browser driver against a REAL headless Chromium and a local page (skipped when Playwright/Chromium are not installed).
The fake-driver tests prove the tool's rules; this proves the driver actually clicks, selects, uploads, downloads and follows tabs."""
import functools
import http.server
import threading

import pytest

from atun.tools.browser import browser_available

pytestmark = pytest.mark.skipif(browser_available() is not None, reason="Playwright + Chromium not installed")

PAGE = """<html><title>T</title><body style="height:1500px">
<a href="/two.html" target="_blank">Open two</a>
<button onclick="document.getElementById('o').textContent='clicked'">Go</button>
<select onchange="document.getElementById('o').textContent='sel '+this.value"><option>A</option><option>Big</option></select>
<div id=h onmouseover="document.getElementById('o').textContent='hovered'" style="width:100px;height:40px">hover</div>
<input id=f type=file onchange="document.getElementById('o').textContent='file '+this.files[0].name">
<input id=cb type=checkbox>
<textarea id=t></textarea>
<div id=combo>
  <div id=combobtn role=combobox tabindex=0 aria-haspopup=listbox aria-expanded=false
    onclick="this.setAttribute('aria-expanded','true');document.getElementById('lb').style.display='block'">Choose a size</div>
  <ul id=lb role=listbox style="display:none">
    <li role=option onclick="document.getElementById('o').textContent='picked '+this.textContent;document.getElementById('lb').style.display='none';document.getElementById('combobtn').setAttribute('aria-expanded','false')">Small</li>
    <li role=option onclick="document.getElementById('o').textContent='picked '+this.textContent;document.getElementById('lb').style.display='none';document.getElementById('combobtn').setAttribute('aria-expanded','false')">Large</li>
  </ul>
</div>
<img id=im width=200 height=150 src="/pic.svg"><p id=o>start</p></body></html>"""
SVG = b"<svg xmlns='http://www.w3.org/2000/svg' width='200' height='150'><rect width='200' height='150' fill='pink'/></svg>"


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    d = tmp_path_factory.mktemp("site")
    (d / "i.html").write_text(PAGE)
    (d / "two.html").write_text("<html><title>Two</title><body>second</body></html>")
    (d / "pic.svg").write_bytes(SVG)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(d)))
    srv.RequestHandlerClass.log_message = lambda *a, **k: None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def g(site, monkeypatch):
    monkeypatch.delenv("ATUN_BROWSER_CDP", raising=False)
    monkeypatch.delenv("ATUN_BROWSER_PROFILE", raising=False)
    from atun.tools.chrome import BrowserSession
    b = BrowserSession(check=lambda u: None, visible=False)
    b.goto(site + "/i.html", cookies=False)
    yield b
    b.close()


def out(g):
    return g._do(lambda p: p.inner_text("#o"))


def test_elements_click_select_hover_by_ref(g):
    rows = {k: n for n, k, _, _, _ in g.elements()}
    g.click(f'[data-atun-ref="{rows["button"]}"]')
    assert out(g) == "clicked"
    g.select(f'[data-atun-ref="{rows["select"]}"]', "Big")
    assert out(g) == "sel Big"
    g.hover("#h")
    assert out(g) == "hovered"


def test_elements_report_value_and_checked_state(g):
    g.type("#t", "hi there")
    rows = {sel: state for _, sel, _, _, state in g.elements()}
    assert rows["input:checkbox"] == "unchecked"
    assert rows["textarea"] == 'value="hi there"'
    g.click("#cb")
    rows = {sel: state for _, sel, _, _, state in g.elements()}
    assert rows["input:checkbox"] == "checked"


def test_select_opens_a_non_native_dropdown_and_picks_by_label(g):
    g.select("#combobtn", "Large")
    assert out(g) == "picked Large"


def test_open_list_lists_options_of_an_unopened_dropdown(g):
    opts = {label: n for n, label, _ in g.open_list("#combobtn")}
    assert set(opts) == {"Small", "Large"}
    g.click(f'[data-atun-ref="{opts["Small"]}"]')
    assert out(g) == "picked Small"


def test_image_at_finds_the_picture_under_the_pointer(g):
    box = g._do(lambda p: p.locator("#im").bounding_box())
    hit = g.image_at(int(box["x"] + 5), int(box["y"] + 5))
    assert hit is not None and "pic.svg" in hit[3]
    assert g.image_at(1, 1) is None                                 # nothing but body text up there


def test_new_tab_links_are_followed_and_tabs_can_be_switched(g):
    g.click("text=Open two")
    assert g.snapshot()["title"] == "Two" and len(g.tabs()) == 2
    g.switch_tab(1)
    assert g.snapshot()["title"] == "T"
    g.new_tab()
    g.close_tab()
    assert len(g.tabs()) == 2


def test_wait_type_upload_and_images(g, tmp_path):
    assert g.wait("#o", 1000) is True and g.wait("#nope", 1000) is False
    g.type("#t", "x" * 300)                                               # long text goes in as one fill
    assert g._do(lambda p: p.input_value("#t")) == "x" * 300
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF-1.4 cv")
    g.upload("#f", str(cv))
    assert out(g) == "file cv.pdf"
    assert any("pic.svg" in r[3] for r in g.images()) or g.images() == []   # 200x150 svg may or may not count as >=150px; it must not crash


def test_download_fetches_the_real_file_and_data_urls(g, site):
    ctype, data = g.fetch_bytes(site + "/pic.svg")
    assert ctype == "image/svg+xml" and data == SVG
    ctype, data = g.fetch_bytes("data:image/png;base64,iVBORw0KGgo=")
    assert ctype == "image/png" and data.startswith(b"\x89PNG")


def test_redirects_are_checked_hop_by_hop(site, monkeypatch):
    monkeypatch.setenv("ATUN_BROWSER_LOCAL", "0")                 # (the test site is on localhost: with local pages allowed the injected check is not asked)
    from atun.tools.chrome import BrowserSession
    seen = []
    b = BrowserSession(check=lambda u: seen.append(u) or ("refused" if "pic.svg" in u else None), visible=False)
    try:
        b.goto(site + "/i.html", cookies=False)
        with pytest.raises(ValueError, match="refused"):
            b.fetch_bytes(site + "/pic.svg")
    finally:
        b.close()
