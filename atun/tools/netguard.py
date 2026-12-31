"""A loopback forwarding proxy that every request of atun's own Chromium goes through.

Playwright's request routing never sees the hop a redirect leads to, so checking there is not enough: a public page could answer 302 to an
internal address. The proxy sees every connection the browser opens (redirects and WebSockets included), judges the host, and connects to
the very address it validated, so a second DNS answer cannot swap it (rebinding)."""
import select
import socket
import socketserver
import threading
import urllib.parse
from typing import Callable, Optional

from atun.tools import web

MAX_HEAD, IDLE_S = 65_536, 60


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        guard: "GuardProxy" = self.server.guard        # type: ignore[attr-defined]
        client = self.request
        client.settimeout(IDLE_S)
        data = b""
        try:
            while b"\r\n\r\n" not in data and len(data) < MAX_HEAD:
                chunk = client.recv(4096)
                if not chunk:
                    return
                data += chunk
            head, sep, rest = data.partition(b"\r\n\r\n")
            if not sep:
                return
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ", 2)
            tunnel = method.upper() == "CONNECT"
            u = urllib.parse.urlsplit("//" + target if tunnel else target)
            host, port = u.hostname, u.port or (443 if tunnel else 80)
            if not host or (not tunnel and u.scheme != "http"):
                return
            upstream = guard.open(host, port, "https" if tunnel else "http")
        except (OSError, ValueError):
            try:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return
        with upstream:
            try:
                if tunnel:
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                else:                                   # one request per connection: the next one is judged on its own
                    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
                    keep = [h for h in lines[1:] if h.split(":", 1)[0].lower() not in ("connection", "proxy-connection", "keep-alive")]
                    rest = "\r\n".join([f"{method} {path} {version}", *keep, "Connection: close", "", ""]).encode("latin-1") + rest
                if rest:
                    upstream.sendall(rest)
                _relay(client, upstream)
            except OSError:
                pass


def _relay(a: socket.socket, b: socket.socket) -> None:
    while True:
        ready, _, _ = select.select([a, b], [], [], IDLE_S)
        if not ready:
            return
        for s in ready:
            chunk = s.recv(65_536)
            if not chunk:
                return
            (b if s is a else a).sendall(chunk)


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class GuardProxy:
    def __init__(self, check: Callable[[str], Optional[str]], allow_local: Callable[[], bool] = lambda: False,
                 on_block: Callable[[str], None] = lambda m: None):
        self.check, self.allow_local, self.on_block = check, allow_local, on_block
        self._srv = _Server(("127.0.0.1", 0), _Handler)
        self._srv.guard = self                          # type: ignore[attr-defined]
        threading.Thread(target=self._srv.serve_forever, daemon=True, name="atun-netguard").start()

    @property
    def server(self) -> str:
        return f"http://127.0.0.1:{self._srv.server_address[1]}"

    def open(self, host: str, port: int, scheme: str) -> socket.socket:
        """A connection to host:port, or OSError when the browser may not reach it."""
        netloc = f"[{host}]" if ":" in host else host
        url = f"{scheme}://{netloc}:{port}/"
        if self.allow_local() and web.is_local_host(url):
            return socket.create_connection((host, port), 15)
        bad = self.check(url)
        if bad:
            self.on_block(f"{url} ({bad})")
            raise OSError(bad)
        if self.check is web.check_url:                  # pinned: connect to the address that was validated, not a fresh lookup
            return web._pinned_connect((host, port), 15)
        return socket.create_connection((host, port), 15)

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


# Chromium must not have a path around the proxy (WebRTC sends UDP on its own).
CHROMIUM_ARGS = ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
