"""Background processes (servers, watchers) and local HTTP checks."""
import urllib.error
import urllib.parse
import urllib.request

from langchain_core.tools import tool

from atun.config import get_settings
from atun.runtime.session import Session
from atun.security.gate import authorize
from atun.security.jail import bwrap_available, bwrap_prefix, wrap_command
from atun.security.redact import redact
from atun.tools.common import cut as _cut


def make_background_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def bg_start(command: str, name: str = "server", wait_port: int = 0, wait_seconds: int = 20) -> str:
        """Start a long-running command (server, watcher) in the background. wait_port waits until that local port accepts connections."""
        msg, by = authorize(sess, command)
        if msg:
            return msg
        run_cmd, env = command, {"TMPDIR": str(sess.tmpdir)}
        if sess.jail_mode == "bwrap":                  # servers run inside the same sandbox as the shell
            if not bwrap_available():
                return "DENIED: jail mode 'bwrap' is required but bubblewrap (bwrap) is not installed"
            s = get_settings()
            prefix = bwrap_prefix(sess.root, sess.scope(), network=s.jail_network, binds=s.jail_binds, cwd=sess.cwd,
                                  cache_dir=sess._state_base() / "jail-cache")
            run_cmd, env = wrap_command(prefix, command), {"TMPDIR": "/tmp"}
        try:
            bp = sess.procs.start(name, run_cmd, sess.cwd or sess.root, env_extra=env)
        except ValueError as e:
            return f"error: {e}"
        sess.on_event(f"▶ background '{bp.name}' (pid {bp.pid}): {command}")
        sess.log("bg.start", command=command, name=bp.name, pid=bp.pid, approved_by=by)
        ready = ""
        if wait_port:
            ok = sess.procs.wait_port(wait_port, float(wait_seconds), bp.name)
            ready = f"port {wait_port} is {'READY' if ok else 'NOT accepting connections (process died or too slow; read the logs)'}\n"
        else:
            import time as _t
            _t.sleep(1.5)
        return f"started '{bp.name}' pid {bp.pid}\n{ready}{sess.procs.tail(bp.name, 25)}"

    @tool
    @hooked
    def bg_logs(name: str = "server", tail: int = 60, grep: str = "") -> str:
        """Latest output of a background process (optional regex `grep`)."""
        try:
            return _cut(sess.procs.tail(name, tail, grep))
        except KeyError as e:
            return f"error: {e}"

    @tool
    @hooked
    def bg_status() -> str:
        """List background processes."""
        rows = sess.procs.status()
        if not rows:
            return "no background processes"
        return "\n".join(f"{r['name']}: pid {r['pid']} {'running' if r['running'] else 'exited ' + str(r['exit'])} "
                         f"up {r['uptime_s']}s  `{r['command']}`" for r in rows)

    @tool
    @hooked
    def bg_stop(name: str = "server") -> str:
        """Stop a background process. Stop the servers you started when done."""
        try:
            r = sess.procs.stop(name)
            sess.log("bg.stop", name=name)
            return r
        except KeyError as e:
            return f"error: {e}"

    @tool
    @hooked
    def http_check(url: str, method: str = "GET", body: str = "", timeout: int = 10) -> str:
        """HTTP request to a LOCAL server (localhost only); returns the status and the start of the body."""
        u = urllib.parse.urlparse(url if "://" in url else "http://" + url)
        if u.hostname not in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            return "error: http_check only allows local URLs (localhost/127.0.0.1)."
        if method.upper() not in ("GET", "POST", "PUT", "DELETE", "HEAD", "PATCH", "OPTIONS"):
            return "error: unsupported method"
        req = urllib.request.Request(u.geturl().replace("0.0.0.0", "127.0.0.1"), method=method.upper(),
                                     data=body.encode() if body else None,
                                     headers={"Content-Type": "application/json"} if body else {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read(4000).decode("utf-8", "replace")
                return f"HTTP {r.status} {r.headers.get('Content-Type', '')}\n{redact(data)}"
        except urllib.error.HTTPError as e:
            return f"HTTP {e.code} {e.reason}\n{redact(e.read(2000).decode('utf-8', 'replace'))}"
        except Exception as e:
            return f"request failed: {e}  (is the server running? check bg_status / bg_logs)"

    return [bg_start, bg_logs, bg_status, bg_stop, http_check]
