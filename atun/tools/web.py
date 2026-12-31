"""web: fresh programming information from outside the model (open by default).

Sources: Stack Overflow (StackExchange API), GitHub issues/PRs and their comments, Hacker News, DuckDuckGo (or Google
Programmable Search when keyed), and any page (HTML -> text). Quiet safeguards only: SSRF block (incl. redirects),
size/time caps, an hour of disk cache, API-key-looking strings are never sent, and results are labelled untrusted."""
import gzip
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Callable, List, Optional, Tuple

from langchain_core.tools import tool

from atun import __version__
from atun.config import get_api_key, state_dir
from atun.runtime.session import Session
from atun.security.redact import UNTRUSTED, scrub  # noqa: F401
from atun.tools.common import cut as _cut
from atun.tools.polite import Politeness

MAX_BYTES, TIMEOUT, TTL = 1_500_000, 15, 3600
UA = f"atun/{__version__} (coding agent; +local)"


# ------------------------------------------------------------------ safety
# UNTRUSTED and scrub live in atun.security.redact (a lower layer, shared with the MCP hub); re-exported here for the tools.


LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def is_local_host(url: str) -> bool:
    """The user's own machine (a dev server on localhost:3000). ATUN_BROWSER_LOCAL=0 turns this off."""
    if os.getenv("ATUN_BROWSER_LOCAL", "1").lower() in ("0", "false", "no", "off"):
        return False
    return (urllib.parse.urlparse(url).hostname or "").lower() in LOCAL_HOSTS


def _unsafe_ip_reason(ip_text: str) -> Optional[str]:
    """None when this address is fine to connect to, else why not (SSRF: no private/loopback/link-local/metadata)."""
    ip = ipaddress.ip_address(ip_text.split("%")[0])
    if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        return f"{ip_text} is not a public address"
    return None


def check_url(url: str, local: bool = False) -> Optional[str]:
    """None when fetching is fine, else the reason (SSRF: only public hosts, http(s)). A fast pre-check, called before
    any request is built (and on every redirect target) so an obviously bad URL never reaches the network at all.
    local=True also allows the machine itself (loopback only: never the LAN or cloud metadata): for a page you were told to open."""
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return "only http(s) URLs are allowed"
    if local and is_local_host(url):
        return None
    try:
        infos = socket.getaddrinfo(u.hostname, None)
    except OSError as e:
        return f"cannot resolve {u.hostname}: {e}"
    for info in infos:
        bad = _unsafe_ip_reason(str(info[4][0]))
        if bad:
            return f"refused: {u.hostname} is {bad}"
    return None


def _pinned_connect(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    """Replaces http.client's default `socket.create_connection`: resolves `host` and validates it HERE, then
    connects to that exact IP. check_url() above runs once, early, as a cheap pre-filter — but the real network
    connection used to re-resolve the hostname ON ITS OWN moments later, a second, independent DNS lookup. A
    short-TTL, attacker-controlled domain can answer with a public IP for the first lookup (passing check_url)
    and with 127.0.0.1 / 169.254.169.254 (cloud metadata) for the second (what actually gets connected to) —
    classic DNS-rebinding SSRF. Doing the resolution and the validation right here, immediately before the one
    and only connect, closes that window: whatever a later DNS answer says no longer matters."""
    host, port = address
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise OSError(f"cannot resolve {host}: {e}") from e
    reasons = []
    for _family, _socktype, _proto, _canon, sockaddr in infos:
        bad = _unsafe_ip_reason(str(sockaddr[0]))
        if bad:
            reasons.append(bad)
            continue
        return socket.create_connection(sockaddr[:2], timeout, source_address)
    raise OSError(f"refused: {host} has no public address ({'; '.join(reasons) or 'no results'})")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    _create_connection = staticmethod(_pinned_connect)      # self.host/self.port are untouched: Host header, SNI and
                                                              # hostname verification all still use the real hostname


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    _create_connection = staticmethod(_pinned_connect)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PinnedHTTPConnection, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(lambda host, **kw: _PinnedHTTPSConnection(host, context=self._context, **kw), req)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        bad = check_url(newurl)
        if bad:
            raise urllib.error.URLError(f"redirect blocked: {bad}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_opener(req, timeout):
    return urllib.request.build_opener(_PinnedHTTPHandler, _PinnedHTTPSHandler, _SafeRedirect).open(req, timeout=timeout)


# ------------------------------------------------------------------ fetching
class Web:
    def __init__(self, opener: Optional[Callable] = None, cache: bool = True, check: Optional[Callable] = None, clock=time.time):
        self.opener, self.cache, self.clock = opener or default_opener, cache, clock
        self.check = check or (lambda u: check_url(u))        # resolved at call time so tests can patch check_url
        self.polite: Optional[Politeness] = None              # robots.txt + pacing for page reads; set by the web tool

    def get(self, url: str, headers: Optional[dict] = None) -> str:
        bad = self.check(url)
        if bad:
            raise ValueError(bad)
        f = state_dir() / "web" / (hashlib.sha1(url.encode()).hexdigest() + ".txt")
        try:
            if self.cache and f.exists() and self.clock() - f.stat().st_mtime < TTL:
                return f.read_text()
        except OSError:
            pass
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip", **(headers or {})})
        with self.opener(req, TIMEOUT) as r:
            raw = r.read(MAX_BYTES + 1)[:MAX_BYTES]
            if "gzip" in (getattr(r, "headers", None) or {}).get("Content-Encoding", ""):
                raw = gzip.decompress(raw)
        text = raw.decode("utf-8", "replace")
        if self.cache:
            try:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(text)
            except OSError:
                pass
        return text

    def json(self, url: str, headers: Optional[dict] = None):
        return json.loads(self.get(url, headers))

    def post_json(self, url: str, body: dict, timeout: int = 45):
        """POST JSON, uncached (used for Google search through the Gemini API)."""
        bad = self.check(url)
        if bad:
            raise ValueError(bad)
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"User-Agent": UA, "Content-Type": "application/json"})
        with self.opener(req, timeout) as r:
            return json.loads(r.read(MAX_BYTES).decode("utf-8", "replace"))

    def get_bytes(self, url: str, limit: int = 25_000_000) -> Tuple[bytes, str]:
        """A file as bytes plus its content type; refuses anything larger than `limit`."""
        bad = self.check(url)
        if bad:
            raise ValueError(bad)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with self.opener(req, TIMEOUT * 4) as r:
            raw = r.read(limit + 1)
            ctype = str((getattr(r, "headers", None) or {}).get("Content-Type", ""))
        if len(raw) > limit:
            raise ValueError(f"file is larger than {limit // 1_000_000} MB")
        return raw, ctype


FILE_LINK = re.compile(r"\.(svg|zip|png|jpe?g|gif|pdf|tgz|tar\.gz|json|csv|xlsx?|docx?|pptx?|puml|ico|webp)(\?|#|$)", re.I)


class _Text(HTMLParser):
    SKIP = {"script", "style", "nav", "footer", "header", "aside", "svg", "noscript", "form", "iframe"}

    def __init__(self, base: str = ""):
        super().__init__(convert_charrefs=True)
        self.out: List[str] = []
        self.skip = 0
        self.pre = 0
        self.base = base
        self.links: List[Tuple[str, str]] = []            # (text, absolute url) in page order
        self._href = ""
        self._atext: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            self._href = urllib.parse.urljoin(self.base, href) if href and not href.startswith(("#", "javascript:", "mailto:")) else ""
            self._atext = []
        elif tag == "img" and not self.skip:
            alt, src = dict(attrs).get("alt"), dict(attrs).get("src")
            if src and FILE_LINK.search(src):
                self.links.append((alt or "image", urllib.parse.urljoin(self.base, src)))
        elif tag == "pre":
            self.pre += 1
            self.out.append("\n```\n")
        elif tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"):
            self.out.append("\n" + ("# " if tag in ("h1", "h2", "h3") else ""))

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag == "a" and self._href:
            label = " ".join("".join(self._atext).split())[:80] or self._href.rsplit("/", 1)[-1]
            self.links.append((label, self._href))
            self._href = ""
        elif tag == "pre" and self.pre:
            self.pre -= 1
            self.out.append("\n```\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data if self.pre else re.sub(r"\s+", " ", data))
            if self._href:
                self._atext.append(data)


def html_to_text(html: str, base: str = "") -> str:
    """Readable text of a page; with `base` the page's links are kept: downloadable files first, then the other links."""
    p = _Text(base)
    try:
        p.feed(html)
    except Exception:
        pass
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", "".join(p.out))).strip()
    if not base or not p.links:
        return text
    seen: set = set()
    files: List[str] = []
    pages: List[str] = []
    for label, url in p.links:
        if url in seen or not url.startswith("http"):
            continue
        seen.add(url)
        (files if FILE_LINK.search(url) else pages).append(f"- {label}: {url}")
    extra = (["", "downloadable files on this page:"] + files[:40] if files else []) + (["", "other links:"] + pages[:25] if pages else [])
    return text + "\n" + "\n".join(extra)


# ------------------------------------------------------------------ sources
def q(s: str) -> str:
    return urllib.parse.quote_plus(scrub(s)[:300])


def stackoverflow(w: Web, query: str, n: int = 4) -> str:
    d = w.json(f"https://api.stackexchange.com/2.3/search/advanced?order=desc&sort=relevance&q={q(query)}&site=stackoverflow&pagesize={n}")
    items = d.get("items", [])
    if not items:
        return "Stack Overflow: no results"
    ids = ";".join(str(i["question_id"]) for i in items[:2])
    best: dict = {}
    try:
        a = w.json(f"https://api.stackexchange.com/2.3/questions/{ids}/answers?order=desc&sort=votes&site=stackoverflow&filter=withbody&pagesize=6")
        for ans in a.get("items", []):
            best.setdefault(ans["question_id"], ans)
    except Exception:
        pass
    rows = []
    for it in items:
        row = f"- {it['title']} (score {it.get('score', 0)}, {it.get('answer_count', 0)} answers{', accepted' if it.get('is_answered') else ''})\n  {it['link']}"
        ans = best.get(it["question_id"])
        if ans:
            row += f"\n  top answer (score {ans.get('score', 0)}):\n" + "\n".join("    " + l for l in html_to_text(ans.get("body", ""))[:1400].splitlines())
        rows.append(row)
    return "Stack Overflow:\n" + "\n".join(rows)


def _gh_headers() -> dict:
    tok = get_api_key("GITHUB_TOKEN", "GH_TOKEN")
    return {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {tok}"} if tok else {})}


def github(w: Web, query: str, n: int = 6) -> str:
    d = w.json(f"https://api.github.com/search/issues?q={q(query)}&per_page={n}", _gh_headers())
    items = d.get("items", [])
    if not items:
        return "GitHub: no issues or pull requests found"
    rows = []
    for it in items:
        repo = it.get("repository_url", "").rsplit("repos/", 1)[-1]
        kind = "PR" if "pull_request" in it else "issue"
        body = re.sub(r"\s+", " ", it.get("body") or "")[:260]
        rows.append(f"- [{repo}] {kind} {it['state']}: {it['title']} ({it.get('comments', 0)} comments)\n  {it['html_url']}\n  {body}")
    return "GitHub:\n" + "\n".join(rows)


def hackernews(w: Web, query: str, n: int = 5) -> str:
    d = w.json(f"https://hn.algolia.com/api/v1/search?query={q(query)}&tags=story&hitsPerPage={n}")
    hits = d.get("hits", [])
    if not hits:
        return "Hacker News: no results"
    return "Hacker News:\n" + "\n".join(
        f"- {h.get('title')} ({h.get('points', 0)} pts, {h.get('num_comments', 0)} comments)\n  https://news.ycombinator.com/item?id={h.get('objectID')}" for h in hits)


def websearch(w: Web, query: str, n: int = 6) -> str:
    key, cx = get_api_key("GOOGLE_CSE_KEY"), get_api_key("GOOGLE_CSE_ID")
    if key and cx:
        d = w.json(f"https://www.googleapis.com/customsearch/v1?key={key}&cx={cx}&q={q(query)}&num={min(n, 10)}")
        rows = [f"- {i['title']}\n  {i['link']}\n  {i.get('snippet', '')}" for i in d.get("items", [])]
        return "Google:\n" + "\n".join(rows) if rows else "Google: no results"
    return parse_duckduckgo(w.get(f"https://html.duckduckgo.com/html/?q={q(query)}"), n)


def parse_duckduckgo(html: str, n: int = 6) -> str:
    """Results of DuckDuckGo's HTML page: one block per result, so a missing snippet never swallows the next result; ads are dropped."""
    rows: List[str] = []
    blocks = re.split(r'(?=<div[^>]+class="[^"]*\bresult\b[^"]*")', html)
    for block in blocks[1:]:
        head = block[:400]
        if "result--ad" in head or "ad_provider" in block[:1500] or "/y.js?" in block[:1500]:
            continue
        a = re.search(r'<a\b[^>]*class="[^"]*result__a[^"]*"[^>]*>(.*?)</a>', block, re.S)
        if not a:
            continue
        tag = re.search(r'<a\b[^>]*class="[^"]*result__a[^"]*"[^>]*>', block).group(0)  # type: ignore[union-attr]
        href_m = re.search(r'href="([^"]+)"', tag)
        if not href_m:
            continue
        href = href_m.group(1)
        if "uddg=" in href:
            href = urllib.parse.unquote(href.split("uddg=", 1)[1].split("&", 1)[0])
        elif href.startswith("//"):
            href = "https:" + href
        if not href.startswith("http"):
            continue
        snip = re.search(r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div|td)>', block, re.S)
        title = html_to_text(a.group(1))
        rows.append(f"{len(rows) + 1}. {title}\n   {href}" + (f"\n   {html_to_text(snip.group(1))[:220]}" if snip else ""))
        if len(rows) >= n:
            break
    return "Web results (open one of these URLs; do not guess others):\n" + "\n".join(rows) if rows else "Web: no results"


def google(w: Web, query: str, n: int = 8) -> str:
    """Real Google results through the Gemini API's Google Search grounding (uses your Gemini key and its quota)."""
    key = get_api_key("GEMINI_API_KEY", "GOOGLE_API_KEY")
    if not key:
        raise ValueError("no Gemini key (atun setup-provider gemini) for Google search")
    from atun.llm.providers import limits_for
    from atun.llm.ratelimit import RateLimiter
    model = "gemini-3.1-flash-lite"
    limits = limits_for(model)
    if limits is not None:
        RateLimiter(model, limits).acquire(500)                # shares the minute/day budget with the chat models
    body = {"contents": [{"parts": [{"text": "Search the web and list the most relevant pages for: " + scrub(query)[:300]}]}],
            "tools": [{"google_search": {}}]}
    d = w.post_json(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}", body)
    cand = (d.get("candidates") or [{}])[0]
    text = " ".join(p.get("text", "") for p in cand.get("content", {}).get("parts", [])).strip()
    chunks = (cand.get("groundingMetadata") or {}).get("groundingChunks", [])
    rows = [f"- {c['web'].get('title', '')}\n  {c['web'].get('uri', '')}" for c in chunks if c.get("web")][:n]
    if not rows and not text:
        return "Google: no results"
    return "Google:\n" + ("\n".join(rows) + "\n" if rows else "") + (f"summary: {text[:900]}" if text else "")


def github_listing(w: Web, url: str) -> Optional[str]:
    """A github.com repo/tree URL -> the folder's entries with raw download URLs (guessing raw URLs is what 404s)."""
    m = re.match(r"https://github\.com/([\w.\-]+)/([\w.\-]+)(?:/tree/([^/]+)(?:/(.*))?)?/?$", url)
    if not m:
        return None
    o, r, ref, sub = m.groups()
    api = f"https://api.github.com/repos/{o}/{r}/contents/{sub or ''}" + (f"?ref={ref}" if ref else "")
    items = w.json(api, _gh_headers())
    if isinstance(items, dict):
        items = [items]
    rows = [f"{'dir ' if i['type'] == 'dir' else 'file'} {i['path']}" + (f"  {i['download_url']}" if i.get("download_url") else "") for i in items[:80]]
    return f"{o}/{r} {sub or '(root)'}:\n" + "\n".join(rows)


def github_thread(w: Web, url: str) -> Optional[str]:
    """An issue/PR URL -> its body and comments via the REST API (the HTML page is mostly noise)."""
    m = re.match(r"https://github\.com/([\w.\-]+)/([\w.\-]+)/(?:issues|pull)/(\d+)", url)
    if not m:
        return None
    o, r, n = m.groups()
    issue = w.json(f"https://api.github.com/repos/{o}/{r}/issues/{n}", _gh_headers())
    comments = w.json(f"https://api.github.com/repos/{o}/{r}/issues/{n}/comments?per_page=20", _gh_headers())
    out = [f"{issue.get('title')} [{issue.get('state')}] by {issue.get('user', {}).get('login')}", (issue.get("body") or "")[:1800]]
    for c in comments:
        out.append(f"--- {c.get('user', {}).get('login')}:\n{(c.get('body') or '')[:900]}")
    return "\n".join(out)


SOURCES = {"google": google, "stackoverflow": stackoverflow, "github": github, "hn": hackernews, "web": websearch}


def research(w: Web, query: str, source: str = "auto") -> str:
    query = query.strip()
    if re.match(r"https?://", query):
        try:
            listing = github_listing(w, query)
            if listing is not None:
                return listing
            thread = github_thread(w, query)
            if thread is not None:
                return thread
            if w.polite is not None and not is_local_host(query):
                refused = w.polite.allowed(query)
                if refused:
                    return "error: " + refused
                w.polite.wait(query)
            return html_to_text(w.get(query), base=query)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return ("error: 404, that URL does not exist. Do NOT guess URLs: search first (web with a query, source=google), "
                        "then open a URL that appears in the results; for a GitHub folder pass the repo/tree URL to list it.")
            raise
    names = ["web", "stackoverflow", "github"] if source in ("auto", "") else [source]        # DuckDuckGo first: free, no key, no quota
    if any(n not in SOURCES for n in names):
        return f"error: unknown source {source!r}; use one of {', '.join(SOURCES)} or auto, or pass a URL as the query"
    parts = []
    for n in names:
        try:
            parts.append(SOURCES[n](w, query))
        except Exception as e:
            parts.append(f"{n}: unavailable ({str(e)[:100]})")
    return "\n\n".join(parts)


def make_web_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def web(query: str, source: str = "auto") -> str:
        """Look things up on the internet: error messages, library docs, known bugs, how others solved it. source: auto (DuckDuckGo + StackOverflow + GitHub issues), web (DuckDuckGo only), google (needs the Gemini key, uses its quota), stackoverflow, github, hn. Never guess URLs: search first, then open a URL from the results. Pass a URL as query to read that page (GitHub issue/PR URLs return the comments; a GitHub repo/tree URL lists its files with download links). Use when stuck or when the user asks to search."""
        try:
            w = Web(opener=sess.web_opener)
            if getattr(sess, "_polite", None) is None:
                sess._polite = Politeness(w.opener, UA)         # one per session: remembers robots.txt and the last hit per host
            w.polite = sess._polite
            return UNTRUSTED + _cut(research(w, query, source), 6000)
        except Exception as e:
            return f"error: {str(e)[:200]}"

    @tool
    @hooked
    def fetch_file(url: str, path: str, overwrite: bool = False) -> str:
        """Download a file (image, SVG, PDF, archive, data) from a URL into the project, e.g. logos or icons: fetch_file(url, 'assets/logo.svg'). Use a URL taken from search results or a GitHub folder listing; never a guessed one."""
        if sess.plan_only:
            return "plan mode: downloading is disabled."
        try:
            from atun.tools.documents import approve_write
            f = sess.resolve(path, "write")
            if f.exists() and not overwrite:
                return f"REFUSED: {sess.rel(f)} already exists. Pick another name or pass overwrite=true."
            refusal = approve_write(sess, f, path, f"(download {url})")
            if refusal:
                return refusal
            data, ctype = Web(opener=sess.web_opener).get_bytes(url)
            head = data[:300].lstrip().lower()
            if f.suffix.lower() == ".svg" and not (head.startswith(b"<svg") or head.startswith(b"<?xml") or b"<svg" in head):
                return f"error: the URL did not return an SVG (got {ctype or 'unknown type'}); check the URL from a search result"
            if f.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".pdf") and head.startswith((b"<!doctype html", b"<html")):
                return f"error: the URL returned a web page, not a {f.suffix} file"
            sess.before_mutation()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)
            sess.edits.append((sess.rel(f), None))
            sess.mark_read(f)
            sess.note_artifact(f, f"downloaded from {url[:60]}", tool="fetch_file")
            sess.log("download", url=url, path=path, bytes=len(data))
            return f"downloaded {sess.rel(f)}: {len(data):,} bytes ({ctype or 'unknown type'})"
        except urllib.error.HTTPError as e:
            return (f"error: HTTP {e.code}. " + ("Do NOT guess URLs: search with web(source=google), or list a GitHub folder by passing "
                                                   "its repo/tree URL to web." if e.code == 404 else ""))
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:250]}"

    return [web, fetch_file]
