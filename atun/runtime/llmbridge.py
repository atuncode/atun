"""A tiny local HTTP endpoint that lets scripts the agent writes (any language) call the SAME model the agent uses.

Why: a data job often needs the model for the fuzzy part (realistic names and messages, classification, extraction, summaries)
while code does the rest. Python scripts use `atun_llm.ask(...)`; anything else uses curl:
    curl -s -H "X-Atun-Token: $ATUN_LLM_TOKEN" -d '{"prompt": "..."}' "$ATUN_LLM_URL/ask"
Safety: loopback only, random port, per-session token, bounded body/size/number of calls, requests are served one at a time
(the model handles one at a time anyway). It is reachable only while the session lives."""
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

MAX_BODY = 200_000
MAX_TOKENS = 4000

HELPER = '''"""Call the model atun is using from a script. Needs ATUN_LLM_URL / ATUN_LLM_TOKEN (set for you by run_code).

    from atun_llm import ask, ask_json
    text = ask("Write a one-line product description for a red kettle")
    rows = ask_json("Give 5 realistic customer names with a city, as a JSON list of {name, city}")
"""
import json
import os
import urllib.error
import urllib.request


def ask(prompt, system="", json_mode=False, max_tokens=1500, timeout=600):
    url, token = os.environ.get("ATUN_LLM_URL"), os.environ.get("ATUN_LLM_TOKEN")
    if not url or not token:
        raise RuntimeError("ATUN_LLM_URL / ATUN_LLM_TOKEN are not set: run this script with atun's run_code tool")
    body = json.dumps({"prompt": prompt, "system": system, "json": json_mode, "max_tokens": max_tokens}).encode()
    req = urllib.request.Request(url + "/ask", body, {"X-Atun-Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)["text"]
    except urllib.error.HTTPError as e:
        raise RuntimeError("model call failed: " + e.read().decode(errors="replace")[:300]) from None


def ask_json(prompt, system="", max_tokens=1500):
    return json.loads(ask(prompt, system, True, max_tokens))
'''


class LLMBridge:
    def __init__(self, ask: Callable[[str, str, bool, int], str], max_calls: int = 200):
        self._ask = ask
        self.max_calls = max_calls
        self.calls = 0
        self.token = secrets.token_hex(16)
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def reset(self) -> None:
        self.calls = 0

    def start(self) -> "LLMBridge":
        if self._server is not None:
            return self
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):          # never write request logs to the user's terminal
                pass

            def _send(self, code: int, obj: dict) -> None:
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._send(200, {"ok": True}) if self.path == "/health" else self._send(404, {"error": "not found"})

            def do_POST(self):
                if self.path != "/ask":
                    return self._send(404, {"error": "not found"})
                if not secrets.compare_digest(self.headers.get("X-Atun-Token", ""), bridge.token):
                    return self._send(403, {"error": "bad or missing X-Atun-Token"})
                size = int(self.headers.get("Content-Length") or 0)
                if size > MAX_BODY:
                    return self._send(413, {"error": f"request larger than {MAX_BODY} bytes"})
                try:
                    req = json.loads(self.rfile.read(size) or b"{}")
                    prompt = str(req["prompt"])
                except (ValueError, KeyError, TypeError):
                    return self._send(400, {"error": 'send JSON like {"prompt": "..."}'})
                with bridge._lock:
                    if bridge.calls >= bridge.max_calls:
                        return self._send(429, {"error": f"limit of {bridge.max_calls} model calls per run reached"})
                    bridge.calls += 1
                    try:
                        text = bridge._ask(prompt, str(req.get("system", "")), bool(req.get("json", False)),
                                           min(int(req.get("max_tokens", 1500)), MAX_TOKENS))
                    except Exception as e:  # the model being down must come back as an error, not hang the script
                        return self._send(502, {"error": f"{type(e).__name__}: {str(e)[:300]}"})
                self._send(200, {"text": text})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="atun-llm-bridge")
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
