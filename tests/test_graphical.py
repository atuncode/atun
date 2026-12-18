"""browser tool (visible window): action routing, plan-mode limits, secret and SSRF safeguards, screenshots. Fake window, no display needed."""
import pytest

from atun.runtime.session import Session
from atun.tools.registry import make_tools


class FakeGui:
    def __init__(self):
        self.log, self.blocked, self.page = [], [], {"title": "Shop", "url": "https://shop.example", "text": "Prices\nTuna $9"}

    def goto(self, url, cookies=True):
        self.log.append(("goto", url))
        return "cookie banner: clicked 'Accept all'" if "cookie" in url else ""
    def accept_cookies(self):
        self.log.append(("cookies",))
        return ""
    def click(self, selector="", text=""): self.log.append(("click", selector, text))
    def type(self, selector, text, submit=False): self.log.append(("type", selector, text, submit))
    def press(self, key): self.log.append(("press", key))
    def scroll(self, n): self.log.append(("scroll", n))
    def back(self): self.log.append(("back",))
    def snapshot(self, limit=3000): return self.page
    def links(self): return [["Tuna", "https://shop.example/i/1"], ["", "javascript:void(0)"]]
    def items(self, selector): return [{"tag": "a", "text": "Tuna\n$9", "href": "https://shop.example/i/1", "src": ""}] if selector == "a" else []
    def screenshot(self): return b"\x89PNGfake"
    def hover(self, selector="", text=""): self.log.append(("hover", selector, text))
    def mouse(self, x, y, click=False): self.log.append(("mouse", x, y, click))
    def select(self, selector, option): self.log.append(("select", selector, option))
    def open_list(self, selector):
        self.log.append(("options", selector))
        return [[1, "Small", False], [2, "Large", True]]
    def wait(self, selector="", ms=1000):
        self.log.append(("wait", selector, ms))
        return selector != "#never"
    def images(self, offset=0):
        self.log.append(("images", offset))
        return [[1, 513, 598, "https://encrypted-tbn0.gstatic.com/images?q=x", "flower"], [2, 200, 150, "inline image", ""]]
    def image_at(self, x, y):
        self.log.append(("imageat", x, y))
        return [1, 400, 300, "https://img.example/under-pointer.jpg", ""] if (x, y) == (10, 10) else None
    def elements(self): return [[1, "a", "Tuna", "https://shop.example/i/1", ""], [2, "input:text", "search", "", 'value="tuna"']]
    def tabs(self): return [[1, "Shop", "https://shop.example", False], [2, "Cart", "https://shop.example/cart", True]]
    def new_tab(self, url=""): self.log.append(("newtab", url))
    def switch_tab(self, i): self.log.append(("tab", i))
    labels = {"#send": "Send", "#next": "Next", "#apply": "Easy Apply"}
    def label_of(self, selector="", text=""): return self.labels.get(selector, text or "thing")
    def label_at(self, x, y): return "Send" if (x, y) == (5, 5) else "ok"
    def text_of(self, selector=""): return "Dear team, I am interested." if selector in ("#msg", "") else ""
    def fill_text(self, selector, text): self.log.append(("fill", selector, text))
    def upload(self, selector, path): self.log.append(("upload", selector, path))
    def close_tab(self): self.log.append(("closetab",))
    def wait_human(self, seconds):
        self.log.append(("human", seconds))
        return self.page["url"].startswith("https://shop")
    def source_of(self, selector): return "https://img.example/flower.jpg"
    def fetch_bytes(self, url): return ("image/jpeg", b"\xff\xd8fakejpeg") if "flower" in url else ("text/html", b"<html>")
    def close(self): self.log.append(("close",))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("atun.tools.graphical.check_url", lambda u, local=False: None)
    s = Session(root=tmp_path, mode="auto")
    s.gui_driver = FakeGui()
    return s, {t.name: t for t in make_tools(s)}["browser"]


def test_open_read_links_extract_scroll_back(env):
    s, b = env
    out = b.invoke({"action": "open", "url": "https://shop.example"})
    assert out.startswith("[web content") and "Tuna $9" in out and ("goto", "https://shop.example") in s.gui_driver.log
    links = b.invoke({"action": "links"})
    assert "1 links" in links and "javascript" not in links
    assert "Tuna / $9" in b.invoke({"action": "extract", "selector": "a"})
    assert "no element matches" in b.invoke({"action": "extract", "selector": "table"})
    b.invoke({"action": "scroll", "amount": 900})
    b.invoke({"action": "back"})
    assert ("scroll", 900) in s.gui_driver.log and ("back",) in s.gui_driver.log


def test_click_type_press_and_their_argument_checks(env):
    s, b = env
    b.invoke({"action": "click", "text": "Details"})
    b.invoke({"action": "type", "selector": "#q", "text": "tuna", "key": "Enter"})
    b.invoke({"action": "press", "key": "Tab"})
    assert s.gui_driver.log == [("click", "", "Details"), ("type", "#q", "tuna", True), ("press", "Tab")]
    assert "needs a selector" in b.invoke({"action": "click"}) and "needs a key" in b.invoke({"action": "press"})
    assert "unknown action" in b.invoke({"action": "fly"})


def test_secrets_are_never_typed_and_private_urls_never_opened(env, monkeypatch):
    s, b = env
    assert "REFUSED" in b.invoke({"action": "type", "selector": "#k", "text": "AIza" + "x" * 35}) and not s.gui_driver.log
    monkeypatch.setattr("atun.tools.graphical.check_url", lambda u, local=False: "refused: not a public address")
    assert "not a public address" in b.invoke({"action": "open", "url": "http://127.0.0.1:9/x"}) and not s.gui_driver.log


def test_plan_mode_allows_only_passive_actions(env):
    s, b = env
    s.plan_only = True
    assert "plan mode" in b.invoke({"action": "click", "text": "Buy"}) and "plan mode" in b.invoke({"action": "type", "selector": "a", "text": "x"})
    assert "Tuna" in b.invoke({"action": "read"}) and ("click", "", "Buy") not in s.gui_driver.log


def test_screenshot_goes_into_the_project_and_never_overwrites(env, tmp_path):
    s, b = env
    assert "saved shot.png" in b.invoke({"action": "screenshot", "path": "shot.png"}) and (tmp_path / "shot.png").read_bytes().startswith(b"\x89PNG")
    assert "REFUSED" in b.invoke({"action": "screenshot", "path": "shot.png"}) and "needs path" in b.invoke({"action": "screenshot", "path": "x.txt"})


def test_close_and_blocked_requests_are_reported(env):
    s, b = env
    s.gui_driver.blocked = ["http://10.0.0.1/x (refused)"]
    assert "refused by safety check" in b.invoke({"action": "read"})
    assert b.invoke({"action": "close"}) == "browser closed" and ("close",) in s.gui_driver.log


def test_elements_then_act_by_ref(env):
    s, b = env
    out = b.invoke({"action": "elements"})
    assert "[1] a 'Tuna'" in out and "[2] input:text" in out and "2 interactive elements" in out and 'value="tuna"' in out
    b.invoke({"action": "click", "ref": 1})
    b.invoke({"action": "type", "ref": 2, "text": "tuna", "key": "Enter"})
    b.invoke({"action": "hover", "ref": 1})
    b.invoke({"action": "select", "ref": 2, "text": "Large"})
    assert s.gui_driver.log == [("click", '[data-atun-ref="1"]', ""), ("type", '[data-atun-ref="2"]', "tuna", True),
                                ("hover", '[data-atun-ref="1"]', ""), ("select", '[data-atun-ref="2"]', "Large")]


def test_mouse_wait_and_tabs(env):
    s, b = env
    b.invoke({"action": "move", "x": 100, "y": 50})
    b.invoke({"action": "clickat", "x": 10, "y": 20})
    assert "needs x and y" in b.invoke({"action": "move"})
    assert "did not appear" in b.invoke({"action": "wait", "selector": "#never"}) and "Tuna" in b.invoke({"action": "wait", "selector": "#ok"})
    assert "* 2. Cart" in b.invoke({"action": "tabs"})
    b.invoke({"action": "newtab", "url": "https://shop.example/x"})
    b.invoke({"action": "tab", "amount": 1})
    b.invoke({"action": "closetab"})
    assert ("mouse", 100, 50, False) in s.gui_driver.log and ("mouse", 10, 20, True) in s.gui_driver.log
    assert ("newtab", "https://shop.example/x") in s.gui_driver.log and ("tab", 1) in s.gui_driver.log and ("closetab",) in s.gui_driver.log


def test_plan_mode_blocks_the_new_active_actions_only(env):
    s, b = env
    s.plan_only = True
    assert "plan mode" in b.invoke({"action": "clickat", "x": 1, "y": 1}) and "plan mode" in b.invoke({"action": "select", "ref": 1, "text": "x"})
    assert "interactive elements" in b.invoke({"action": "elements"}) and "Cart" in b.invoke({"action": "tabs"})


def test_new_tab_url_is_checked(env, monkeypatch):
    s, b = env
    monkeypatch.setattr("atun.tools.graphical.check_url", lambda u, local=False: "refused: not a public address")
    assert "not a public address" in b.invoke({"action": "newtab", "url": "http://10.0.0.1"}) and not s.gui_driver.log


def test_download_saves_an_image_with_extension_and_refuses_bad_cases(env, tmp_path, monkeypatch):
    s, b = env
    out = b.invoke({"action": "download", "ref": 3, "path": "pics/flower"})
    assert "saved pics/flower.jpg" in out and (tmp_path / "pics/flower.jpg").read_bytes().startswith(b"\xff\xd8")
    assert "REFUSED" in b.invoke({"action": "download", "ref": 3, "path": "pics/flower.jpg"})            # never overwrites
    assert "not a downloadable type" in b.invoke({"action": "download", "url": "https://x.example/page", "path": "p"})
    assert "needs path" in b.invoke({"action": "download", "ref": 3})
    s.plan_only = True
    assert "plan mode" in b.invoke({"action": "download", "ref": 3, "path": "z"})
    s.plan_only = False
    monkeypatch.setattr("atun.tools.graphical.check_url", lambda u, local=False: "refused: not a public address")
    assert "not a public address" in b.invoke({"action": "download", "url": "http://10.0.0.1/flower.jpg", "path": "q"})


def test_robot_check_tells_the_model_to_ask_the_user_not_to_bypass_it(env):
    s, b = env
    s.gui_driver.page = {"title": "Google", "url": "https://www.google.com/sorry/index?continue=x", "text": "Our systems have detected unusual traffic"}
    out = b.invoke({"action": "read"})
    assert "ROBOT CHECK" in out and "action=human" in out and "Do not try to bypass" in out
    s.gui_driver.page = {"title": "Shop", "url": "https://shop.example", "text": "Prices"}
    assert "ROBOT CHECK" not in b.invoke({"action": "read"})


def test_human_handoff_waits_then_continues_or_reports_still_blocked(env):
    s, b = env
    assert "Prices" in b.invoke({"action": "human", "amount": 30}) and ("human", 30) in s.gui_driver.log
    s.gui_driver.page = {"title": "Google", "url": "https://www.google.com/sorry/x", "text": "unusual traffic"}
    assert "still there" in b.invoke({"action": "human"}) and ("human", 120) in s.gui_driver.log


def test_cookie_banner_is_reported_on_open_and_on_demand(env):
    s, b = env
    assert "clicked 'Accept all'" in b.invoke({"action": "open", "url": "https://cookie.example"})
    assert "no cookie banner found" in b.invoke({"action": "cookies"}) and ("cookies",) in s.gui_driver.log
    assert "[" not in b.invoke({"action": "open", "url": "https://shop.example"}).split("Tuna $9")[-1]


def test_profile_is_opt_in_and_private(tmp_path, monkeypatch):
    from atun.tools.graphical import CONSENT_BUTTON, profile_dir
    monkeypatch.delenv("ATUN_BROWSER_PROFILE", raising=False)
    assert profile_dir() is None
    monkeypatch.setenv("ATUN_BROWSER_PROFILE", str(tmp_path / "prof"))
    d = profile_dir()
    assert d == tmp_path / "prof" and d.is_dir() and oct(d.stat().st_mode)[-3:] == "700"
    for ok in ("Accept all", "Aceptar todo", "Tout accepter", "Alle akzeptieren", "I agree"):
        assert CONSENT_BUTTON.match(ok)
    for no in ("Reject all", "Manage preferences", "Accept the terms of the subscription", "Delete account"):
        assert not CONSENT_BUTTON.match(no)


def test_stale_ref_tells_the_model_to_list_elements_again(env):
    s, b = env
    def boom(selector): raise RuntimeError('Failed to find element matching selector "[data-atun-ref=\\"9\\"]"')
    s.gui_driver.source_of = boom
    out = b.invoke({"action": "download", "ref": 9, "path": "x"})
    assert "no longer exists" in out and "elements again" in out


def test_images_lists_largest_first_with_refs_for_download(env):
    s, b = env
    out = b.invoke({"action": "images"})
    assert "[1] 513x598 https://encrypted-tbn0.gstatic.com" in out and "[2] 200x150 inline image" in out and "download with ref=N" in out
    assert "offset 0" in out
    b.invoke({"action": "images", "amount": 20})
    assert ("images", 20) in s.gui_driver.log


def test_imageat_finds_or_reports_nothing_there(env):
    s, b = env
    out = b.invoke({"action": "imageat", "x": 10, "y": 10})
    assert "[1] 400x300 https://img.example/under-pointer.jpg" in out and "ref=1" in out
    assert "no image at" in b.invoke({"action": "imageat", "x": 1, "y": 1})
    assert "needs x and y" in b.invoke({"action": "imageat"})


def test_options_opens_a_dropdown_and_lists_its_entries(env):
    s, b = env
    out = b.invoke({"action": "options", "selector": "#size"})
    assert "[1] 'Small'" in out and "[2] 'Large' (selected)" in out and ("options", "#size") in s.gui_driver.log
    assert "needs ref or selector" in b.invoke({"action": "options"})


def asked(s, answer):
    s.questions = []
    s.ask_user = lambda q: (s.questions.append(q), answer)[1]


def test_send_and_apply_buttons_always_need_the_users_yes_even_in_auto_mode(env):
    s, b = env
    assert s.mode == "auto"
    asked(s, "yes")
    assert "USER" not in b.invoke({"action": "click", "selector": "#send"}) and ("click", "#send", "") in s.gui_driver.log
    assert "cannot be undone" in s.questions[0] and "'Send'" in s.questions[0]
    s.gui_driver.log.clear()
    asked(s, "no")
    assert "USER DECLINED" in b.invoke({"action": "click", "selector": "#apply"}) and not s.gui_driver.log
    asked(s, "no")
    b.invoke({"action": "click", "selector": "#next"})                                  # ordinary buttons never ask
    assert not s.questions and ("click", "#next", "") in s.gui_driver.log


def test_without_anyone_to_ask_a_send_is_refused_and_the_draft_is_left(env):
    s, b = env
    s.ask_user = None
    out = b.invoke({"action": "click", "selector": "#send"})
    assert "REFUSED" in out and "nobody can be asked" in out and not s.gui_driver.log
    assert "REFUSED" in b.invoke({"action": "clickat", "x": 5, "y": 5}) and not s.gui_driver.log


def test_copy_paste_and_secrets(env):
    s, b = env
    assert "copied 27 characters" in b.invoke({"action": "copy", "selector": "#msg"})
    b.invoke({"action": "paste", "selector": "#body"})
    assert ("fill", "#body", "Dear team, I am interested.") in s.gui_driver.log
    s.clip = "AIza" + "x" * 35
    assert "REFUSED" in b.invoke({"action": "paste", "selector": "#body"})
    s.clip = ""
    assert "nothing copied" in b.invoke({"action": "paste", "selector": "#body"})


def test_compose_opens_a_filled_draft_and_never_sends(env):
    s, b = env
    out = b.invoke({"action": "compose", "to": "hr@acme.com", "subject": "Application: Data Engineer", "body": "Hello,\nPlease find my CV."})
    url = next(e[1] for e in s.gui_driver.log if e[0] == "goto")
    assert url.startswith("https://mail.google.com/mail/?view=cm") and "to=hr%40acme.com" in url and "su=Application%3A%20Data%20Engineer" in url
    assert "NOT sent" in out and ("click", "#send", "") not in s.gui_driver.log
    assert "needs to=" in b.invoke({"action": "compose"}) and "REFUSED" in b.invoke({"action": "compose", "to": "a@b.c", "body": "key AIza" + "x" * 35})


def test_upload_attaches_a_cv_from_the_project_only(env, tmp_path):
    s, b = env
    (tmp_path / "cv.pdf").write_bytes(b"%PDF-1.4 cv")
    out = b.invoke({"action": "upload", "selector": "input[type=file]", "path": "cv.pdf"})
    assert "attached cv.pdf" in out and ("upload", "input[type=file]", str(tmp_path / "cv.pdf")) in s.gui_driver.log
    assert "not a file" in b.invoke({"action": "upload", "selector": "input[type=file]", "path": "nope.pdf"})
    assert "needs ref/selector" in b.invoke({"action": "upload", "path": "cv.pdf"})
    s.plan_only = True
    assert "plan mode" in b.invoke({"action": "upload", "selector": "input", "path": "cv.pdf"})


def test_chrome_is_found_and_attached_or_started_on_demand(monkeypatch, tmp_path):
    from atun.tools import chrome as G
    monkeypatch.setattr(G, "cdp_alive", lambda u: True)
    assert G.ensure_chrome(9333) == "http://127.0.0.1:9333"                            # already running: just attach
    monkeypatch.setattr(G, "cdp_alive", lambda u: False)
    monkeypatch.setattr(G, "chrome_exe", lambda: None)
    with pytest.raises(RuntimeError, match="no Chrome"):
        G.ensure_chrome(9333)
    started = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(G, "chrome_exe", lambda: "/usr/bin/fake-chrome")
    monkeypatch.setattr("subprocess.Popen", lambda cmd, **kw: started.append((cmd, kw)))
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(G, "cdp_alive", lambda u, n=iter([False, False, True]): next(n))
    assert G.ensure_chrome(9333) == "http://127.0.0.1:9333"
    cmd = started[0][0]
    assert cmd[0] == "/usr/bin/fake-chrome" and "--remote-debugging-port=9333" in cmd and any(a.startswith("--user-data-dir=") and "chrome-profile" in a for a in cmd)
    assert oct((tmp_path / ".config/atun/chrome-profile").stat().st_mode)[-3:] == "700"
