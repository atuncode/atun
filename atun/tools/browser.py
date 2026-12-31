"""browse / browse_save: scraping with a real headless browser (Playwright + Chromium) running in atun's backend.

`web` (urllib) is for search and static pages; this is for pages that need JavaScript, for CSS-selector extraction, for seeing which
network calls (XHR/JSON APIs) a page makes, and for saving a page as pdf/png/html/md/json/csv/docx.
Safeguards: every request the page makes (subresources and redirects too) must target a public http(s) host; fresh private context per
call (no cookies kept, no downloads, no service workers); time, request and size caps; results are labelled untrusted."""
import json
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from langchain_core.tools import tool

from atun.runtime import deps
from atun.runtime.session import Session
from atun.tools.common import cut as _cut
from atun.tools.netguard import CHROMIUM_ARGS, GuardProxy
from atun.tools.web import UNTRUSTED, _Text, check_url, html_to_text, scrub

TIMEOUT_S, MAX_REQUESTS, MAX_ITEMS, MAX_HTML = 25, 300, 200, 2_000_000
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36 atun"
INSTALL_HINT = ("the browser backend is not installed. Run `atun setup` (installs Playwright and Chromium), "
                "or: pip install playwright && playwright install chromium. Meanwhile `web` can read static pages.")
ACTIONS = ("text", "links", "extract", "network", "html")
API_TYPES = {"xhr", "fetch"}


@dataclass
class Rendered:
    url: str = ""
    title: str = ""
    status: int = 0
    html: str = ""
    items: List[dict] = field(default_factory=list)          # elements matching `selector`
    requests: List[dict] = field(default_factory=list)       # {method,url,type,status,ctype,size,preview}
    blocked: List[str] = field(default_factory=list)         # requests refused by the safety check
    data: bytes = b""                                        # screenshot / pdf when asked


@dataclass
class Options:
    selector: str = ""
    wait_for: str = ""
    shot: str = ""                                           # "", "png" or "pdf"
    network: bool = False
    block_media: bool = True
    timeout: int = TIMEOUT_S


class PlaywrightDriver:
    """The real browser. Runs in a worker thread: Playwright's sync API refuses to start inside a running asyncio loop."""

    def __init__(self, check: Optional[Callable[[str], Optional[str]]] = None):
        self.check = check or check_url

    def render(self, url: str, o: Options) -> Rendered:
        try:
            import playwright.sync_api  # noqa: F401
        except ImportError:
            raise RuntimeError(INSTALL_HINT) from None
        with ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(self._render, url, o).result(timeout=o.timeout * 3 + 30)

    def _render(self, url: str, o: Options) -> Rendered:
        from playwright.sync_api import Error as PWError
        from playwright.sync_api import TimeoutError as PWTimeout
        from playwright.sync_api import sync_playwright
        out, verdicts = Rendered(), {}
        responses: list = []
        ms = o.timeout * 1000

        def gate(route):
            req = route.request
            u = req.url
            if u.startswith(("data:", "blob:", "about:")):
                return route.continue_()
            host = urllib.parse.urlparse(u).hostname or ""
            if host not in verdicts:
                verdicts[host] = self.check(u)
            if verdicts[host]:
                out.blocked.append(f"{u[:120]} ({verdicts[host]})")
                return route.abort()
            if len(responses) >= MAX_REQUESTS or (o.block_media and not o.shot and req.resource_type in ("image", "media", "font")):
                return route.abort()
            return route.continue_()

        with sync_playwright() as pw:
            guard = GuardProxy(self.check, on_block=out.blocked.append)          # redirects never reach `gate`: the proxy judges them
            try:
                browser = pw.chromium.launch(headless=True, proxy={"server": guard.server}, args=CHROMIUM_ARGS)
            except PWError as e:
                guard.close()
                raise RuntimeError(INSTALL_HINT + " (" + str(e).splitlines()[0][:120] + ")") from None
            try:
                ctx = browser.new_context(user_agent=BROWSER_UA, accept_downloads=False, service_workers="block",
                                          viewport={"width": 1280, "height": 900})
                ctx.route("**/*", gate)
                page = ctx.new_page()
                page.set_default_timeout(ms)
                page.on("response", lambda r: responses.append(r))
                resp = page.goto(url, wait_until="domcontentloaded")
                out.status = resp.status if resp else 0
                try:
                    page.wait_for_load_state("networkidle", timeout=min(ms, 8000))        # many sites never go idle: not an error
                except PWTimeout:
                    pass
                if o.wait_for:
                    try:
                        page.wait_for_selector(o.wait_for, timeout=min(ms, 10000))
                    except PWTimeout:
                        out.blocked.append(f"wait_for {o.wait_for!r} never appeared")
                out.url, out.title = page.url, page.title()
                out.html = page.content()[:MAX_HTML]
                if o.selector:
                    out.items = page.eval_on_selector_all(o.selector, """els => els.slice(0, %d).map(e => ({
                        tag: e.tagName.toLowerCase(), text: (e.innerText || e.textContent || '').trim().slice(0, 600),
                        href: e.href || '', src: e.src || '', alt: e.alt || ''}))""" % MAX_ITEMS)
                if o.network:
                    previews = 0
                    for r in responses[:MAX_REQUESTS]:
                        rq = r.request
                        row = {"method": rq.method, "url": rq.url, "type": rq.resource_type, "status": r.status,
                               "ctype": r.headers.get("content-type", "").split(";")[0], "size": int(r.headers.get("content-length", 0) or 0), "preview": ""}
                        if rq.resource_type in API_TYPES and "json" in row["ctype"] and previews < 15:
                            try:
                                row["preview"] = r.text()[:500]
                                previews += 1
                            except PWError:
                                pass
                        out.requests.append(row)
                if o.shot == "png":
                    out.data = page.screenshot(full_page=True, type="png")
                elif o.shot == "pdf":
                    page.emulate_media(media="print")
                    out.data = page.pdf(format="A4", print_background=True)
            finally:
                browser.close()
                guard.close()
        return out


def make_driver(sess: Session) -> Any:
    return getattr(sess, "browser_driver", None) or PlaywrightDriver()


# ------------------------------------------------------------------ formatting
def page_text(r: Rendered, limit: int) -> str:
    return f"{r.title}\n{r.url}  (HTTP {r.status})\n\n" + _cut(html_to_text(r.html, base=r.url), limit)


def page_links(r: Rendered) -> str:
    p = _Text(r.url)
    p.feed(r.html)
    seen, rows = set(), []
    for label, u in p.links:
        if u in seen or not u.startswith("http"):
            continue
        seen.add(u)
        rows.append(f"- {label}: {u}")
    return f"{len(rows)} links on {r.url}\n" + "\n".join(rows[:150])


def page_items(r: Rendered, selector: str) -> str:
    if not r.items:
        return f"no element matches {selector!r} on {r.url}. Try action=html to see the rendered markup, or wait_for=<selector> if it loads late."
    rows = []
    for i, it in enumerate(r.items, 1):
        extra = " ".join(f"{k}={it[k]}" for k in ("href", "src", "alt") if it.get(k))
        rows.append(f"{i}. {re.sub(chr(10) + '+', ' / ', it['text'])[:300]}" + (f"  [{extra}]" if extra else ""))
    return f"{len(r.items)} elements for {selector!r} on {r.url}\n" + "\n".join(rows)


def page_network(r: Rendered) -> str:
    api = [q for q in r.requests if q["type"] in API_TYPES]
    other: Dict[str, int] = {}
    for q in r.requests:
        if q["type"] not in API_TYPES:
            other[q["type"]] = other.get(q["type"], 0) + 1
    rows = [f"{len(r.requests)} requests made by {r.url}; data/API calls (XHR/fetch) first:"]
    for q in api:
        prev = re.sub(r"\s+", " ", q["preview"])[:300]
        rows.append(f"- {q['method']} {q['status']} {q['ctype'] or '?'} {q['url'][:200]}" + (f"\n    {prev}" if prev else ""))
    if not api:
        rows.append("- (none: the page content is in the HTML itself)")
    rows.append("other: " + ", ".join(f"{k} x{v}" for k, v in sorted(other.items())))
    if r.blocked:
        rows.append("refused by safety check: " + "; ".join(r.blocked[:5]))
    return "\n".join(rows)


def fetch(sess: Session, url: str, o: Options, check: Optional[Callable] = None) -> Rendered:
    bad = (check or check_url)(url)
    if bad:
        raise ValueError(bad)
    if getattr(sess, "browser_driver", None) is None and not deps.chromium_ok() and not deps.ensure(sess, "chromium"):
        raise RuntimeError(INSTALL_HINT)                  # missing: installed on demand (asks first unless auto mode), else this message
    sess.log("browse", url=scrub(url)[:200], shot=o.shot, selector=o.selector)
    return make_driver(sess).render(url, o)


def make_browser_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def browse(url: str, action: str = "text", selector: str = "", wait_for: str = "", max_chars: int = 8000) -> str:
        """Open a page in a real headless browser (runs JavaScript) and scrape it. action: text (rendered readable text + links), links (all links), extract (needs selector, a CSS selector such as 'h2 a' or 'table.prices tr': returns each element's text/href), network (the XHR/JSON API calls the page makes: find the real data endpoints), html (rendered markup). wait_for: CSS selector to wait for when content loads late. For static pages or searching use `web`; use this when the page is empty without JavaScript, needs selectors, or you want its API calls. Open URLs from search results, never guessed ones."""
        if action not in ACTIONS:
            return f"error: unknown action {action!r}; use one of {', '.join(ACTIONS)}"
        if action == "extract" and not selector:
            return "error: action=extract needs a CSS selector"
        try:
            r = fetch(sess, url, Options(selector=selector if action == "extract" else "", wait_for=wait_for, network=action == "network"))
            lim = max(1000, min(max_chars, 40000))
            body = {"text": lambda: page_text(r, lim), "links": lambda: page_links(r), "extract": lambda: page_items(r, selector),
                    "network": lambda: page_network(r), "html": lambda: _cut(r.html, lim)}[action]()
            return UNTRUSTED + _cut(scrub(body), lim + 500)
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:300]}"

    @tool
    @hooked
    def browse_save(url: str, path: str, selector: str = "", wait_for: str = "", overwrite: bool = False) -> str:
        """Scrape a page and save it into the project; the file extension picks the format: .pdf (print-quality page), .png (full-page screenshot), .html (rendered markup), .md/.txt (readable text), .json/.csv (the elements matching `selector`: text, href, src), .docx/.odt/.epub (page text as a document). Never overwrites unless overwrite=true. To write a designed report from what you scraped use doc_write instead."""
        if sess.plan_only:
            return "plan mode: saving is disabled."
        try:
            from atun.tools.documents import approve_write, write_document
            f = sess.resolve(path, "write")
            ext = f.suffix.lower()
            if f.exists() and not overwrite:
                return f"REFUSED: {sess.rel(f)} already exists. Pick another name or pass overwrite=true."
            if ext in (".json", ".csv") and not selector:
                return f"error: saving {ext} needs a CSS selector for the elements to keep"
            refusal = approve_write(sess, f, path, f"(scraped from {url})")
            if refusal:
                return refusal
            r = fetch(sess, url, Options(selector=selector, wait_for=wait_for, shot=ext[1:] if ext in (".pdf", ".png") else ""))
            sess.before_mutation()
            f.parent.mkdir(parents=True, exist_ok=True)
            existed = f.exists()
            if ext in (".pdf", ".png"):
                f.write_bytes(r.data)
            elif ext in (".html", ".htm"):
                f.write_text(r.html)
            elif ext in (".md", ".markdown", ".txt"):
                f.write_text(f"# {r.title}\n\nSource: {r.url}\n\n" + html_to_text(r.html, base=r.url) + "\n")
            elif ext == ".json":
                f.write_text(json.dumps(r.items, indent=2, ensure_ascii=False))
            elif ext == ".csv":
                if not r.items:
                    return f"error: no element matches {selector!r}; nothing saved"
                write_document(f, json.dumps([{k: v for k, v in it.items() if v} | {"text": it.get("text", "")} for it in r.items]))
            else:
                write_document(f, f"# {r.title}\n\nSource: {r.url}\n\n" + html_to_text(r.html, base=r.url))
            sess.mark_read(f)
            if not existed:
                sess.edits.append((sess.rel(f), None))
            sess.note_artifact(f, f"scraped page {r.url[:60]}", tool="browse_save")
            sess.log("browse_save", url=scrub(url)[:200], path=path, bytes=f.stat().st_size)
            return f"saved {sess.rel(f)}: {f.stat().st_size:,} bytes from {r.url} ({r.title[:80]})"
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:300]}"

    return [browse, browse_save]


def browser_available() -> Optional[str]:
    """None when the browser backend works, else why not (used by `atun doctor`)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "playwright is not installed"
    try:
        with sync_playwright() as pw:
            return None if Path(pw.chromium.executable_path).exists() else "chromium is not installed (playwright install chromium)"
    except Exception as e:
        return str(e)[:120]
