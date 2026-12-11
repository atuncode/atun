"""Polite scraping: read a site's robots.txt before fetching its pages and keep a pause between requests to the same host.

Only for pages the agent reads from arbitrary sites (the `web` tool with a URL); API calls (search, GitHub, StackOverflow) and local hosts are
exempt. Failing to read robots.txt does not block (a missing file means everything is allowed); a site that disallows the page does, with a
message that says so. The user can override with ATUN_IGNORE_ROBOTS=1."""
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, Optional, Tuple
from urllib.robotparser import RobotFileParser

AGENT = "atun"
MIN_DELAY = 1.0                    # seconds between two requests to one host
MAX_DELAY = 10.0                   # a site's Crawl-delay is honoured up to this
ROBOTS_TTL = 3600


class Politeness:
    def __init__(self, opener: Callable, ua: str, clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        self.opener, self.ua, self.clock, self.sleep = opener, ua, clock, sleep
        self._robots: Dict[str, Tuple[float, Optional[RobotFileParser]]] = {}
        self._last: Dict[str, float] = {}

    def _parser(self, origin: str) -> Optional[RobotFileParser]:
        hit = self._robots.get(origin)
        if hit and self.clock() - hit[0] < ROBOTS_TTL:
            return hit[1]
        rp: Optional[RobotFileParser] = RobotFileParser()
        try:
            req = urllib.request.Request(origin + "/robots.txt", headers={"User-Agent": self.ua})
            with self.opener(req, 10) as r:
                rp.parse(r.read(500_000).decode("utf-8", "replace").splitlines())      # type: ignore[union-attr]
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):                       # the RFC: a protected robots.txt means "keep out"
                rp.parse(["User-agent: *", "Disallow: /"])     # type: ignore[union-attr]
            else:
                rp = None                                  # 404 and the like: no rules
        except Exception:
            rp = None                                      # unreachable: do not block on a network hiccup
        self._robots[origin] = (self.clock(), rp)
        return rp

    def allowed(self, url: str) -> Optional[str]:
        """None when fetching is fine, else the reason (the message the model and the user see)."""
        if os.environ.get("ATUN_IGNORE_ROBOTS") == "1":
            return None
        u = urllib.parse.urlsplit(url)
        rp = self._parser(f"{u.scheme}://{u.netloc}")
        if rp is not None and not rp.can_fetch(AGENT, url):
            return (f"{u.netloc} asks automated clients not to fetch this page (robots.txt). Do not work around it: tell the user, "
                    "use another source, or ask them to open it themselves (ATUN_IGNORE_ROBOTS=1 overrides, their decision).")
        return None

    def wait(self, url: str) -> float:
        """Pause so the same host is not hit faster than its Crawl-delay (default MIN_DELAY). Returns the seconds slept."""
        u = urllib.parse.urlsplit(url)
        host = u.netloc
        rp = self._robots.get(f"{u.scheme}://{host}", (0, None))[1]
        delay = MIN_DELAY
        try:
            d = rp.crawl_delay(AGENT) or rp.crawl_delay("*") if rp is not None else None
            if d:
                delay = min(float(d), MAX_DELAY)
        except Exception:
            pass
        slept = max(0.0, self._last[host] + delay - self.clock()) if host in self._last else 0.0
        if slept:
            self.sleep(slept)
        self._last[host] = self.clock() + slept
        return slept
