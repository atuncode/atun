"""The browser driver: one Chromium/Chrome window that atun controls through Playwright, kept open between calls.

With a display, the first of these that works: the user's running Chrome (when they allowed it at chrome://inspect/#remote-debugging), the installed
Chrome with atun's saved profile, the bundled Chromium with a fresh private profile (also what runs headless). ATUN_BROWSER_CDP=auto|<url> and
ATUN_BROWSER_PROFILE override that. In a Chrome atun only attached to, everything (safety gate, pointer, tab list) is limited to the tabs atun
opened and the ones those open. Requests go through a public-address gate, a visible pointer glides to what atun clicks, cookie banners are
accepted, and nothing here decides whether an action is allowed: that is the tool's job (tools/graphical.py). Playwright's sync objects belong
to one thread, so every call runs on a single worker thread, which also keeps serving the browser while atun is idle."""
import atexit
import os
import re
import socket
import sys
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from atun.config import display_usable
from atun.tools.browser import BROWSER_UA, INSTALL_HINT, MAX_ITEMS
from atun.tools.netguard import CHROMIUM_ARGS, GuardProxy
from atun.tools.web import check_url, is_local_host

MAX_DOWNLOAD = 25_000_000
DL_TYPES = ("image/", "application/pdf", "text/", "application/json", "application/zip", "application/octet-stream")
IMAGES_JS = """(offset) => {
  document.querySelectorAll('[data-atun-ref]').forEach(e => e.removeAttribute('data-atun-ref'));
  const all = [...document.images].filter(i => i.naturalWidth >= 150 && i.naturalHeight >= 100 && i.getBoundingClientRect().width > 20)
    .sort((a, b) => b.naturalWidth * b.naturalHeight - a.naturalWidth * a.naturalHeight);
  return all.slice(offset, offset + 20).map((i, k) => { const n = offset + k + 1; i.setAttribute('data-atun-ref', String(n));
    return [n, i.naturalWidth, i.naturalHeight, (i.currentSrc || i.src).startsWith('data:') ? 'inline image' : (i.currentSrc || i.src).slice(0, 110), (i.alt || '').slice(0, 50)]; });
}"""
IMAGE_AT_JS = """([x, y]) => {
  const el = document.elementFromPoint(x, y);
  let img = null;
  if (el && el.tagName === 'IMG') img = el;
  else if (el && el.tagName !== 'BODY' && el.tagName !== 'HTML') img = el.closest('img') || el.querySelector('img');   // a thumbnail's wrapping link/div, not a blind page-wide search
  if (!img) return null;
  document.querySelectorAll('[data-atun-ref]').forEach(e => e.removeAttribute('data-atun-ref'));
  img.setAttribute('data-atun-ref', '1');
  return [1, img.naturalWidth, img.naturalHeight, (img.currentSrc || img.src).startsWith('data:') ? 'inline image' : (img.currentSrc || img.src).slice(0, 110), (img.alt || '').slice(0, 50)];
}"""
ELEMENTS_JS = """() => {
  const vis = e => { const r = e.getBoundingClientRect(), st = getComputedStyle(e);
    return r.width > 2 && r.height > 2 && st.visibility !== 'hidden' && st.display !== 'none'; };
  document.querySelectorAll('[data-atun-ref]').forEach(e => e.removeAttribute('data-atun-ref'));
  const q = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link],[role=tab],[role=menuitem],[role=combobox],[role=checkbox],[role=radio],[onclick]';
  const out = []; let n = 0;
  for (const e of document.querySelectorAll(q)) {
    if (!vis(e) || out.length >= 80) continue;
    e.setAttribute('data-atun-ref', String(++n));
    const label = (e.innerText || e.value || e.getAttribute('aria-label') || e.placeholder || e.title || e.alt || e.name || '').trim().replace(/\\s+/g, ' ').slice(0, 70);
    const tag = e.tagName.toLowerCase();
    const bits = [];
    if (tag === 'input' && (e.type === 'checkbox' || e.type === 'radio')) {
      bits.push(e.checked ? 'checked' : 'unchecked');
    } else if (tag === 'input' && e.type === 'password') {
      if (e.value) bits.push('has value');                     // never echo a password's contents
    } else if (tag === 'input' || tag === 'textarea') {
      if (e.value) bits.push('value=' + JSON.stringify(e.value.slice(0, 60)));
    } else if (tag === 'select') {
      const opt = e.options[e.selectedIndex];
      if (opt) bits.push('selected=' + JSON.stringify(opt.text.trim().slice(0, 60)));
    } else if (e.getAttribute('role') === 'checkbox' || e.getAttribute('role') === 'radio') {
      bits.push(e.getAttribute('aria-checked') === 'true' ? 'checked' : 'unchecked');
    } else if (e.hasAttribute('aria-expanded')) {
      bits.push(e.getAttribute('aria-expanded') === 'true' ? 'expanded' : 'collapsed');
    }
    if (e.required || e.getAttribute('aria-required') === 'true') bits.push('required');
    if (e.getAttribute('aria-invalid') === 'true') bits.push('invalid');
    out.push([n, tag + (e.type && tag === 'input' ? ':' + e.type : ''), label, e.href || '', bits.join(', ')]);
  }
  return out;
}"""
OPTIONS_JS = """() => {
  document.querySelectorAll('[data-atun-ref]').forEach(e => e.removeAttribute('data-atun-ref'));
  const vis = e => { const r = e.getBoundingClientRect(), st = getComputedStyle(e);
    return r.width > 2 && r.height > 2 && st.visibility !== 'hidden' && st.display !== 'none'; };
  const containers = [...document.querySelectorAll("[role=listbox],[role=menu],[role=tree],ul[role],[data-radix-popper-content-wrapper]")].filter(vis);
  const q = '[role=option],[role=menuitem],[role=menuitemradio],[role=menuitemcheckbox],[role=treeitem],li,a,button';
  const seen = new Set(); const out = []; let n = 0;
  for (const c of (containers.length ? containers : [document.body])) {
    for (const e of c.querySelectorAll(q)) {
      if (seen.has(e) || !vis(e) || out.length >= 60) continue;
      seen.add(e);
      const label = (e.innerText || e.getAttribute('aria-label') || e.title || '').trim().replace(/\\s+/g, ' ').slice(0, 70);
      if (!label) continue;
      e.setAttribute('data-atun-ref', String(++n));
      out.push([n, label, e.getAttribute('aria-selected') === 'true']);
    }
  }
  return out;
}"""
CAPTCHA = re.compile(r"google\.com/sorry|unusual traffic|are you a robot|verify (that )?you are (a )?human|captcha|cf-challenge|just a moment\.\.\.", re.I)
SHOT_JS_LINKS = "els => els.slice(0, 150).map(a => [(a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 80), a.href])"


def profile_dir() -> Optional[Path]:
    """ATUN_BROWSER_PROFILE=1 (or a folder) keeps cookies/logins between sessions, owner-only. Off by default: a fresh private profile each time."""
    v = os.environ.get("ATUN_BROWSER_PROFILE", "").strip()
    if not v or v.lower() in ("0", "false", "no", "off"):
        return None
    d = Path(v).expanduser() if v.lower() not in ("1", "true", "yes", "on") else Path.home() / ".config" / "atun" / "browser-profile"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


CONSENT_BUTTON = re.compile(r"^\s*(accept( all)?( cookies)?|i accept|i agree|agree( and continue)?|allow all( cookies)?|accept and continue|got it|ok(ay)?|"
                            r"aceptar( todo| todas)?( las cookies)?|acepto|estoy de acuerdo|permitir todo|"
                            r"tout accepter|accepter( et continuer)?|alle akzeptieren|akzeptieren|zustimmen|accetta( tutto| tutti)?|aceitar( tudo| todos)?|concordo|"
                            r"accepteren|alles accepteren)\s*$", re.I)
CONSENT_IDS = "#onetrust-accept-btn-handler, #L2AGLb, button#accept-all, [data-testid='accept-all'], .cc-allow, .fc-cta-consent, #CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll"


CURSOR_JS = """(() => {
  if (window.__atunCursor) return;
  const mk = () => {
    if (!document.body || document.getElementById('atun-cursor')) return;
    const c = document.createElement('div'); c.id = 'atun-cursor';
    c.style.cssText = 'position:fixed;left:0;top:0;width:26px;height:26px;z-index:2147483647;pointer-events:none;transition:none;transform:translate(-100px,-100px)';
    c.innerHTML = '<svg width="26" height="26" viewBox="0 0 24 24"><path d="M3 2l7 19 2.6-7.4L20 11z" fill="#ff2d55" stroke="#fff" stroke-width="1.6" stroke-linejoin="round"/></svg>';
    document.body.appendChild(c);
  };
  window.__atunCursor = true;
  window.__atunMove = (x, y) => { mk(); const c = document.getElementById('atun-cursor'); if (c) c.style.transform = 'translate(' + x + 'px,' + y + 'px)'; };
  document.addEventListener('mousemove', e => window.__atunMove(e.clientX, e.clientY), true);
  document.addEventListener('mousedown', e => {
    mk(); const r = document.createElement('div');
    r.style.cssText = 'position:fixed;left:' + (e.clientX - 18) + 'px;top:' + (e.clientY - 18) + 'px;width:36px;height:36px;border-radius:50%;border:3px solid #ff2d55;z-index:2147483646;pointer-events:none;opacity:.9;transition:all .45s ease-out';
    document.body.appendChild(r);
    requestAnimationFrame(() => { r.style.transform = 'scale(1.9)'; r.style.opacity = '0'; });
    setTimeout(() => r.remove(), 600);
  }, true);
})();"""


# Buttons that cannot be undone or that speak for the user. Clicking one always needs the user's explicit yes, in every mode.


def chrome_exe() -> Optional[str]:
    """The user's own Chrome/Chromium on Linux, macOS or Windows."""
    import shutil
    names = ["google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "chrome", "msedge"]
    for n in names:
        if (w := shutil.which(n)):
            return w
    cands = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Chromium.app/Contents/MacOS/Chromium",
             "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            cands += [os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"), os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")]
    return next((c for c in cands if os.path.exists(c)), None)


def cdp_url(port: int = 9222) -> str:
    return f"http://127.0.0.1:{port}"


def cdp_alive(url: str) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/json/version", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def ensure_chrome(port: int = 9222) -> str:
    """ATUN_BROWSER_CDP=auto: attach to the Chrome already listening on the port, else start the user's Chrome with a dedicated, owner-only profile
    (their main profile and tabs are never touched; sign in once in this window and it is remembered). Returns the CDP address."""
    import subprocess
    import time
    url = cdp_url(port)
    if cdp_alive(url):
        return url
    exe = chrome_exe()
    if not exe:
        raise RuntimeError("no Chrome/Chromium/Edge found: install Google Chrome, or unset ATUN_BROWSER_CDP to use the bundled Chromium")
    prof = Path.home() / ".config" / "atun" / "chrome-profile"
    prof.mkdir(parents=True, exist_ok=True, mode=0o700)
    kw: Dict[str, Any] = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        kw["creationflags"] = 0x00000008 | 0x00000200                  # detached: Chrome outlives atun
    else:
        kw["start_new_session"] = True
    subprocess.Popen([exe, f"--remote-debugging-port={port}", f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check"], **kw)
    for _ in range(40):
        if cdp_alive(url):
            return url
        time.sleep(0.5)
    raise RuntimeError(f"started {exe} but it never opened the debug port {port} (is another Chrome using that profile?)")


def user_data_dirs() -> List[Path]:
    """Where the user's everyday Chrome/Chromium keeps its profile."""
    home = Path.home()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        return [base / "Google" / "Chrome" / "User Data", base / "Chromium" / "User Data"]
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
        return [base / "Google" / "Chrome", base / "Chromium"]
    return [home / ".config" / "google-chrome", home / ".config" / "chromium"]


def live_chrome(dirs: Optional[List[Path]] = None) -> Optional[str]:
    """The address of the user's running Chrome when it allows remote debugging (chrome://inspect/#remote-debugging), else None. That mode has
    no /json/version to ask: Chrome writes the port and the connection path to DevToolsActivePort. ATUN_BROWSER_LIVE=0 never attaches."""
    if os.environ.get("ATUN_BROWSER_LIVE", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    for d in user_data_dirs() if dirs is None else dirs:
        try:
            port, path = (d / "DevToolsActivePort").read_text().split()
            if not path.startswith("/devtools/"):
                continue
            with socket.create_connection(("127.0.0.1", int(port)), timeout=1):      # the file stays behind when Chrome is gone
                return f"ws://127.0.0.1:{int(port)}{path}"
        except (OSError, ValueError):
            continue
    return None


def want_visible() -> bool:
    if os.environ.get("ATUN_BROWSER_HEADLESS"):
        return False
    return sys.platform != "linux" or display_usable()


class BrowserSession:
    """One Chromium window. Playwright's sync objects belong to the thread that made them, so every call runs on one worker thread."""

    def __init__(self, check: Optional[Callable[[str], Optional[str]]] = None, visible: Optional[bool] = None):
        self.check = check or check_url
        self.visible = want_visible() if visible is None else visible
        self.local = False                                 # the page being shown is on this machine (a dev server): its own requests to localhost are fine
        self._ex: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(max_workers=1, thread_name_prefix="atun-browser")
        self._pw: Any = None
        self._browser: Any = None
        self._page: Any = None
        self._ctx: Any = None
        self._attached = False                                          # driving the user's own Chrome
        self._mine: List[Any] = []                                      # tabs atun opened (closed on exit; the user's own tabs are never touched)
        self.mode = ""                                      # which browser this is, in words for the user
        self._notice = ""                                   # said once, with the first result
        self._stop = threading.Event()
        self._verdicts: Dict[str, Optional[str]] = {}
        self.blocked: List[str] = []
        self._guard: Optional[GuardProxy] = None
        self._violation = ""                                # a redirect reached somewhere it must not: the page is discarded
        # plain atexit runs after the worker thread is shut down, too late to close atun's tabs in the user's Chrome
        getattr(threading, "_register_atexit", atexit.register)(self.close)
        self._gone = False                                  # the window or connection was closed under us

    # -- everything below runs on the worker thread
    def _start(self) -> Any:
        if self._page is not None:
            if not self._gone and (self._browser is None or self._browser.is_connected()):
                if self._page.is_closed():                              # the user closed atun's tab
                    left = self._pages()
                    self._page = left[-1] if left else self._own(self._ctx.new_page())
                return self._page
            self._drop()                                                # Chrome was closed, or remote debugging switched off
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise RuntimeError(INSTALL_HINT) from None
        self._pw = sync_playwright().start()
        try:
            ctx = self._connect()
        except Exception:
            self._drop()
            raise
        self._ctx = ctx
        self._mine = []
        self._gone = False
        ctx.on("close", lambda _: setattr(self, "_gone", True))
        if self._attached:                                              # their browser: wire only our own tabs, and leave their dialogs open
            ctx.on("dialog", self._dialog)
            self._page = self._own(ctx.new_page())
        else:
            ctx.route("**/*", self._gate)
            ctx.on("request", self._watch_redirect)
            ctx.add_init_script(CURSOR_JS)                              # a visible pointer: Chromium does not draw Playwright's virtual mouse
            self._page = self._own(ctx.pages[0] if ctx.pages else ctx.new_page())
        ctx.set_default_timeout(20000)
        threading.Thread(target=self._heartbeat, args=(self._ex,), name="atun-browser-idle", daemon=True).start()
        return self._page

    def _connect(self) -> Any:
        """Open or attach to a browser and return its context (see the module docstring for the order)."""
        prof = profile_dir()
        cdp = os.environ.get("ATUN_BROWSER_CDP", "").strip()
        auto = cdp.lower() in ("auto", "1", "true", "yes", "on")
        why = ""
        if self.visible and not prof and (auto or not cdp) and (live := live_chrome()):
            try:
                ctx = self._attach(live, timeout=60000)                 # Chrome asks the user to allow it
                self.mode = "your running Chrome (atun works only in the tabs it opens)"
                self._notice = self.mode
                return ctx
            except Exception as e:
                why = f"could not connect to your running Chrome ({str(e).splitlines()[0][:100]}); "
                cdp, auto = "", False
        if auto:
            cdp = ensure_chrome(int(os.environ.get("ATUN_BROWSER_CDP_PORT", "9222")))
        if cdp:
            try:
                ctx = self._attach(cdp)
            except Exception as e:
                raise RuntimeError(f"cannot attach to Chrome at {cdp}: check it is running with remote debugging, "
                                   f"or unset ATUN_BROWSER_CDP. ({str(e).splitlines()[0][:100]})") from None
            self.mode = self._notice = f"the Chrome at {cdp} (atun works only in the tabs it opens)"
            return ctx
        self._attached = False
        self._guard = GuardProxy(self.check, lambda: self.local, self.blocked.append)      # every connection of a browser we start goes through it
        proxy = {"server": self._guard.server}
        size = "--start-maximized" if self.visible else "--window-size=1280,900"
        args = [size, *CHROMIUM_ARGS]
        opts: Dict[str, Any] = dict(accept_downloads=False, service_workers="block", no_viewport=self.visible)
        if not self.visible:
            opts["viewport"] = {"width": 1280, "height": 900}
        exe = chrome_exe() if self.visible and not prof else None
        if exe:
            own = Path.home() / ".config" / "atun" / "chrome-profile"
            try:
                own.mkdir(parents=True, exist_ok=True, mode=0o700)
                ctx = self._pw.chromium.launch_persistent_context(str(own), executable_path=exe, headless=False, args=args, proxy=proxy, **opts)
                self.mode = "Chrome with atun's saved profile (logins are remembered)"
                self._notice = why + self.mode
                return ctx
            except Exception as e:                                      # e.g. another atun session holds the profile
                why += f"could not start your installed Chrome ({str(e).splitlines()[0][:100]}); "
        opts["user_agent"] = BROWSER_UA
        try:
            if prof:                                                    # opt-in: logins and consent choices survive between sessions
                ctx = self._pw.chromium.launch_persistent_context(str(prof), headless=not self.visible, args=args, proxy=proxy, **opts)
                self.mode = f"Chromium with the profile in {prof}"
            else:
                self._browser = self._pw.chromium.launch(headless=not self.visible, args=args, proxy=proxy)
                ctx = self._browser.new_context(**opts)
                self.mode = "a private test Chromium (no saved logins)"
        except Exception as e:
            raise RuntimeError(INSTALL_HINT + " (" + str(e).splitlines()[0][:120] + ")") from None
        self._notice = why + self.mode if self.visible else why
        return ctx

    def _attach(self, url: str, timeout: float = 30000) -> Any:
        """Connect to a Chrome that is already running, without changing its download folder, focus or media settings."""
        try:
            self._browser = self._pw.chromium.connect_over_cdp(url, timeout=timeout, no_defaults=True)
        except TypeError:                                               # an older Playwright has no such switch
            self._browser = self._pw.chromium.connect_over_cdp(url, timeout=timeout)
        self._attached = True
        return self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()

    def _own(self, page: Any) -> Any:
        """Record a tab as atun's. In an attached Chrome the gate and pointer are set on it alone."""
        if page in self._mine:
            return page
        self._mine.append(page)
        if self._attached:
            page.route("**/*", self._gate)
            page.on("request", self._watch_redirect)
            page.add_init_script(CURSOR_JS)
            page.on("popup", self._own)
        return page

    def _pages(self) -> List[Any]:
        """The tabs atun may list and drive: all of them in its own browser, only its own in an attached one."""
        return [p for p in self._mine if not p.is_closed()] if self._attached else self._ctx.pages

    def _dialog(self, dialog: Any) -> None:
        """Playwright dismisses every dialog unless someone listens: dismiss ours, leave the user's on screen."""
        if dialog.page in self._mine:
            try:
                dialog.dismiss()
            except Exception:
                pass

    def _heartbeat(self, ex: Any) -> None:
        """Playwright's sync API answers paused requests only while a call is running, so pages would freeze between atun's actions
        (a person signing in by hand, a page still loading). Keep a short call running whenever nothing else is."""
        def pump():
            page = next((p for p in (self._pages() if self._ctx is not None else []) if not p.is_closed()), None)
            if page is not None:
                page.wait_for_timeout(100)
        while not self._stop.wait(0.02):
            try:
                ex.submit(pump).result()
            except RuntimeError:
                return                                                  # the worker is shut down
            except Exception:
                self._stop.wait(0.5)

    def _drop(self) -> None:
        """Forget a browser that is gone or never started."""
        self._stop.set()
        self._stop = threading.Event()
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        if self._guard is not None:
            self._guard.close()
        self._page = self._browser = self._pw = self._ctx = self._guard = None
        self._mine = []
        self._attached = False

    def take_notice(self) -> str:
        said, self._notice = self._notice, ""
        return said

    def _adopt_new_tab(self, before: int) -> None:
        """A click may open a new tab (target=_blank, window.open): follow it like a person would."""
        try:
            self._page.wait_for_timeout(250)                            # Playwright delivers the new page lazily
        except Exception:
            pass
        pages = self._pages()
        if len(pages) > before:
            self._page = self._own(pages[-1])
            try:
                self._page.wait_for_load_state("domcontentloaded", timeout=8000)
            except Exception:
                pass
            url = self._page.url                    # in an attached Chrome a popup's first request leaves before it can be gated: never show it
            if self._attached and url.startswith("http") and not (self.local and is_local_host(url)) and (bad := self.check(url)):
                self._violation = f"{url[:100]} ({bad})"

    def _gate(self, route) -> None:
        u = route.request.url
        if u.startswith(("data:", "blob:", "about:")):
            return route.continue_()
        host = urllib.parse.urlparse(u).hostname or ""
        from_local, main = self._requester(route.request)
        if self.local and main and (not from_local or (route.request.is_navigation_request() and not is_local_host(u))):
            self.local = False                              # the tab left this machine (a link, a script): localhost closes
        if self.local and from_local and is_local_host(u):  # a local page loading from localhost; a public page never gets to
            return route.continue_()
        if host not in self._verdicts:
            self._verdicts[host] = self.check(u)
        if self._verdicts[host]:
            self.blocked.append(f"{u[:100]} ({self._verdicts[host]})")
            return route.abort()
        return route.continue_()

    def _requester(self, request) -> tuple:
        """(is the asking frame on this machine or still blank, is it the tab's main frame)."""
        try:
            frame = request.frame
            url = frame.url
            return url in ("", "about:blank") or is_local_host(url), frame.parent_frame is None
        except Exception:
            return False, False

    def _watch_redirect(self, request) -> None:
        """Routing never sees a redirect's target. The guard blocks those in our own Chromium; in an attached Chrome (no guard) the
        request has already left, so the best that can be done is to never show what came back."""
        before = request.redirected_from
        if before is None:
            return
        if is_local_host(request.url):
            bad = None if (self.local and is_local_host(before.url)) else "a redirect from another site to this machine"
        else:
            bad = self.check(request.url)
        if bad:
            self._violation = f"{request.url[:100]} ({bad})"
            self.blocked.append(self._violation)

    def _settle(self, page) -> None:
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
            page.wait_for_load_state("networkidle", timeout=4000)
        except Exception:
            pass

    def _do(self, fn: Callable[[Any], Any]) -> Any:
        assert self._ex is not None, "browser session is closed"
        def run():
            page = self._start()
            self._violation = ""
            try:
                result = fn(page)
            except Exception:
                if not self._violation:
                    raise
            if self._violation:
                try:
                    self._page.goto("about:blank")
                except Exception:
                    pass
                raise ValueError(f"refused: {self._violation}")
            return result
        return self._ex.submit(run).result(timeout=90)

    # -- the actions
    def accept_cookies(self, page: Any = None) -> str:
        """Click a cookie-consent 'accept' button when one is showing (page, then its iframes such as Google's consent dialog). Returns what was clicked."""
        def go(p):
            for _ in range(5):
                for fr in [p] + [f for f in p.frames if f is not p.main_frame]:
                    try:
                        loc = fr.locator(CONSENT_IDS).locator("visible=true")
                        if loc.count():
                            loc.first.click(timeout=2000)
                            self._settle(p)
                            return "consent banner accepted"
                        for b in fr.get_by_role("button").all()[:40]:
                            name = (b.inner_text(timeout=300) or "").strip()
                            if name and CONSENT_BUTTON.match(name) and b.is_visible():
                                b.click(timeout=2000)
                                self._settle(p)
                                return f"cookie banner: clicked {name!r}"
                    except Exception:
                        continue
                p.wait_for_timeout(800)                                 # banners often appear a moment after load
            return ""
        return self._do(go) if page is None else go(page)

    def goto(self, url: str, cookies: bool = True) -> str:
        self.local = is_local_host(url)

        def go(p):
            p.goto(url, wait_until="domcontentloaded")
            self._settle(p)
            return self.accept_cookies(p) if cookies else ""
        return self._do(go)

    @staticmethod
    def _target(p, selector: str, text: str):
        return (p.locator(selector) if selector else p.get_by_text(text, exact=False)).first

    _mx, _my = 40.0, 40.0

    def _glide(self, p, x: float, y: float) -> None:
        """Move the visible pointer to (x, y) in a smooth path, the way a person would."""
        steps = 28 if self.visible else 1
        try:
            p.evaluate("([x, y]) => window.__atunMove && window.__atunMove(x, y)", [self._mx, self._my])    # a fresh page starts where the pointer was
            p.mouse.move(self._mx, self._my)
            p.mouse.move(x, y, steps=steps)
            if self.visible:
                p.wait_for_timeout(250)
        except Exception:
            return
        self._mx, self._my = x, y

    def _glide_to(self, p, loc) -> bool:
        """Scroll an element into view and glide the pointer onto its centre. False when it has no box."""
        try:
            loc.scroll_into_view_if_needed(timeout=5000)
            box = loc.bounding_box()
        except Exception:
            return False
        if not box:
            return False
        self._glide(p, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        return True

    def click(self, selector: str = "", text: str = "") -> None:
        def go(p):
            before = len(self._pages())
            loc = self._target(p, selector, text)
            if self._glide_to(p, loc):
                p.mouse.click(self._mx, self._my)                       # a real mouse click at the pointer
            else:
                loc.click()
            self._adopt_new_tab(before)
            self._settle(self._page)
        self._do(go)

    def hover(self, selector: str = "", text: str = "") -> None:
        def go(p):
            loc = self._target(p, selector, text)
            if not self._glide_to(p, loc):
                loc.hover()
        self._do(go)

    def mouse(self, x: int, y: int, click: bool = False) -> None:
        def go(p):
            self._glide(p, x, y)
            if click:
                before = len(self._pages())
                p.mouse.click(x, y)
                self._adopt_new_tab(before)
                self._settle(self._page)
        self._do(go)

    def _open(self, p, loc) -> None:
        """Click a dropdown/combobox trigger open, unless it already is."""
        if loc.get_attribute("aria-expanded") == "true":
            return
        if self._glide_to(p, loc):
            p.mouse.click(self._mx, self._my)
        else:
            loc.click()
        p.wait_for_timeout(200)                                     # the list's items render a moment after the click

    def select(self, selector: str, option: str) -> None:
        """Pick `option` (by visible label) from a dropdown: a native <select> directly, else open it like a click would and choose the
        matching option from the floating list most sites render instead (ARIA combobox/listbox, menus)."""
        def go(p):
            loc = p.locator(selector).first
            if loc.evaluate("e => e.tagName.toLowerCase()") == "select":
                try:
                    loc.select_option(label=option)
                except Exception:
                    loc.select_option(value=option)
                return
            self._open(p, loc)
            opts = p.evaluate(OPTIONS_JS)
            match = next((n for n, label, _ in opts if option.strip().lower() in label.lower()), None)
            if match is None:
                raise ValueError(f"no option matching {option!r} in the opened list ({len(opts)} options; use action=options to see them)")
            opt_loc = p.locator(f'[data-atun-ref="{match}"]').first
            if self._glide_to(p, opt_loc):
                p.mouse.click(self._mx, self._my)
            else:
                opt_loc.click()
        self._do(go)

    def open_list(self, selector: str) -> List[list]:
        """Open a dropdown/combobox and return its now-visible options with ref numbers (biggest list first), without picking one.
        A native <select> has no list to open: call `select` directly."""
        def go(p):
            loc = p.locator(selector).first
            if loc.evaluate("e => e.tagName.toLowerCase()") == "select":
                raise ValueError("this is a native <select>; call select(option=...) directly, there is no list to open first")
            self._open(p, loc)
            return p.evaluate(OPTIONS_JS)
        return self._do(go)

    def wait(self, selector: str = "", ms: int = 1000) -> bool:
        def go(p):
            if not selector:
                p.wait_for_timeout(max(0, min(ms, 15000)))
                return True
            try:
                p.wait_for_selector(selector, timeout=min(max(ms, 1000), 15000))
                return True
            except Exception:
                return False
        return self._do(go)

    def source_of(self, selector: str) -> str:
        """The image/link address of an element (src, currentSrc or href)."""
        def go(p):
            self._glide_to(p, p.locator(selector).first)                # show which picture is being saved
            return p.eval_on_selector(selector, "e => e.currentSrc || e.src || e.href || (e.querySelector('img') || {}).src || ''")
        return self._do(go)

    def fetch_bytes(self, url: str) -> Any:
        """Download a file with the page's cookies. Redirects are followed by hand so each hop passes the public-address check."""
        import base64
        if url.startswith("data:"):
            head, _, body = url.partition(",")
            raw = base64.b64decode(body) if ";base64" in head else urllib.parse.unquote_to_bytes(body)
            return head[5:].split(";")[0] or "application/octet-stream", raw

        def go(p):
            cur = url
            for _ in range(5):
                bad = None if (self.local and is_local_host(cur)) else self.check(cur)       # a local page may fetch its own files
                if bad:
                    raise ValueError(bad)
                r = self._ctx.request.get(cur, max_redirects=0, timeout=30000, headers={"Referer": p.url})
                if 300 <= r.status < 400 and r.headers.get("location"):
                    cur = urllib.parse.urljoin(cur, r.headers["location"])
                    continue
                if r.status >= 400:
                    raise RuntimeError(f"HTTP {r.status} for {cur[:120]}")
                body = r.body()
                if len(body) > MAX_DOWNLOAD:
                    raise RuntimeError("file is larger than 25 MB")
                return r.headers.get("content-type", "").split(";")[0].strip().lower(), body
            raise RuntimeError("too many redirects")
        return self._do(go)

    def wait_human(self, seconds: int) -> bool:
        """Bring the window to the front and wait until a robot check is gone (the person solves it by hand). True when it cleared."""
        import time
        end = time.time() + max(10, min(seconds, 600))
        self._do(lambda p: p.bring_to_front())
        while time.time() < end:
            snap = self.snapshot(1500)
            if not CAPTCHA.search(snap["url"] + " " + snap["text"][:1500]):
                return True
            time.sleep(2)
        return False

    def label_of(self, selector: str = "", text: str = "") -> str:
        if not selector:
            return text
        return self._do(lambda p: p.locator(selector).first.evaluate(
            "e => (e.innerText || e.value || e.getAttribute('aria-label') || e.getAttribute('data-tooltip') || e.title || '').trim().slice(0, 80)"))

    def label_at(self, x: int, y: int) -> str:
        return self._do(lambda p: p.evaluate("([x, y]) => { const e = document.elementFromPoint(x, y); const b = e && (e.closest('button,a,[role=button],input') || e); "
                                             "return b ? (b.innerText || b.value || b.getAttribute('aria-label') || '').trim().slice(0, 80) : ''; }", [x, y]))

    def text_of(self, selector: str = "") -> str:
        if selector:
            return self._do(lambda p: p.locator(selector).first.evaluate("e => (e.innerText || e.value || e.textContent || '').trim()"))
        return self._do(lambda p: p.evaluate("() => String(window.getSelection())"))

    def fill_text(self, selector: str, text: str) -> None:
        def go(p):
            loc = p.locator(selector).first
            if self._glide_to(p, loc):
                p.mouse.click(self._mx, self._my)
            loc.fill(text)                                              # one step: right for long text and for contenteditable editors such as Gmail's body
        self._do(go)

    def upload(self, selector: str, path: str) -> None:
        def go(p):
            loc = p.locator(selector).first
            if (loc.evaluate("e => e.tagName === 'INPUT' && e.type === 'file'")):
                loc.set_input_files(path)                               # works for the hidden file inputs most sites use
                return
            self._glide_to(p, loc)
            with p.expect_file_chooser(timeout=8000) as fc:             # a visible 'Attach' / 'Upload CV' button opens the chooser
                loc.click()
            fc.value.set_files(path)
        self._do(go)

    def images(self, offset: int = 0) -> List[list]:
        return self._do(lambda p: p.evaluate(IMAGES_JS, max(0, offset)))

    def image_at(self, x: int, y: int) -> Optional[list]:
        """The image under (x, y), if any, given ref=1 for an immediate download; None when there is no image there."""
        return self._do(lambda p: p.evaluate(IMAGE_AT_JS, [x, y]))

    def elements(self) -> List[list]:
        return self._do(lambda p: p.evaluate(ELEMENTS_JS))

    def tabs(self) -> List[list]:
        def go(p):
            return [[i, t.title()[:60], t.url, t is self._page] for i, t in enumerate(self._pages(), 1)]
        return self._do(go)

    def new_tab(self, url: str = "") -> None:
        self.local = is_local_host(url) if url else self.local

        def go(p):
            self._page = self._own(self._ctx.new_page())
            if url:
                self._page.goto(url, wait_until="domcontentloaded")
                self._settle(self._page)
        self._do(go)

    def switch_tab(self, index: int) -> None:
        def go(p):
            pages = self._pages()
            if not 1 <= index <= len(pages):
                raise ValueError(f"no tab {index}; there are {len(pages)}")
            self._page = pages[index - 1]
            self._page.bring_to_front()
        self._do(go)

    def close_tab(self) -> None:
        def go(p):
            if len(self._pages()) > 1:
                p.close()
                self._page = self._pages()[-1]
        self._do(go)

    def type(self, selector: str, text: str, submit: bool = False) -> None:
        def go(p):
            loc = p.locator(selector).first
            if self._glide_to(p, loc):
                p.mouse.click(self._mx, self._my)
            else:
                loc.click()
            loc.fill("")
            if len(text) > 160:
                loc.fill(text)                                          # long text: typing it key by key would take minutes
            else:
                loc.press_sequentially(text, delay=40)                      # real key events: sites like Google ignore a bare fill()
            if submit:
                before, count = p.url, len(self._pages())
                loc.press("Enter")
                try:
                    p.wait_for_url(lambda u: u != before, timeout=6000)  # a search may swap the page or just its content
                except Exception:
                    pass
                self._adopt_new_tab(count)
                self._settle(self._page)
        self._do(go)

    def press(self, key: str) -> None:
        def go(p):
            before = len(self._pages())
            p.keyboard.press(key)
            self._adopt_new_tab(before)
            self._settle(self._page)
        self._do(go)

    def scroll(self, amount: int) -> None:
        self._do(lambda p: p.mouse.wheel(0, amount))

    def back(self) -> None:
        def go(p):
            p.go_back(wait_until="domcontentloaded")
            self._settle(p)
        self._do(go)

    def snapshot(self, limit: int = 3000) -> Dict[str, str]:
        return self._do(lambda p: {"title": p.title(), "url": p.url, "text": p.inner_text("body")[:limit * 3]})

    def links(self) -> List[list]:
        return self._do(lambda p: p.eval_on_selector_all("a[href]", SHOT_JS_LINKS))

    def items(self, selector: str) -> List[dict]:
        return self._do(lambda p: p.eval_on_selector_all(selector, """els => els.slice(0, %d).map(e => ({tag: e.tagName.toLowerCase(),
            text: (e.innerText || e.textContent || '').trim().slice(0, 600), href: e.href || '', src: e.src || ''}))""" % MAX_ITEMS))

    def screenshot(self) -> bytes:
        return self._do(lambda p: p.screenshot(full_page=False, type="png"))

    def close(self) -> None:
        ex, self._ex = self._ex, None
        if ex is None:
            return
        self._stop.set()

        def shut():
            if self._attached:                                          # attached to the user's Chrome: close our tabs, then only disconnect
                for pg in self._mine:
                    try:
                        pg.close()
                    except Exception:
                        pass
            for obj in (self._browser or self._ctx, self._pw):
                try:
                    if obj is not None:
                        obj.close() if obj is not self._pw else obj.stop()
                except Exception:
                    pass
        try:
            ex.submit(shut).result(timeout=15)
        except Exception:
            pass
        ex.shutdown(wait=False)
        if self._guard is not None:
            self._guard.close()
        self._page = self._browser = self._pw = self._ctx = self._guard = None


