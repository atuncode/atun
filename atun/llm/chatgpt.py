"""Sign in with your ChatGPT account (OpenAI's documented flow for open-source apps): atun opens your browser on OpenAI's sign-in page, you approve it
there, and atun receives the result on a loopback address (127.0.0.1) of this machine. Afterwards the models run on your ChatGPT plan (Plus or Pro)
instead of an API key. Like `claude` in Claude Code, but only because OpenAI offers it to apps like this one: https://developers.openai.com/siwc

What the flow is (OAuth 2.0 authorization code with PKCE, no client secret):
  1. first time: the app registers itself in the authorize request (client_id=dynamic_agent_client, agent_name_hint, ext_agent_host_id); OpenAI answers on the
     callback with the issued client id (oaiapp_...), which is saved and used from then on;
  2. the code is exchanged for an access token (1 hour), a refresh token (30 days, rotated at every refresh) and an ID token;
  3. requests go to https://api.openai.com/v1/responses with `Authorization: Bearer <access token>`, `store: false`, `stream: true`, and none of the
     parameters the plan path does not accept (see ChatGPTPlan below);
  4. sign-out revokes the refresh token at OpenAI and forgets the tokens here.
Tokens live in ~/.config/atun/chatgpt-oauth.json (owner-only, written atomically), never in a log, a URL or the conversation.
Not verified against the live service from this code base's tests (they use a fake OpenAI); the first real sign-in is the real test."""
import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from atun.config import config_dir, save_state_values, saved_state

ISSUER = "https://auth.openai.com"
AUTH_URL = ISSUER + "/api/accounts/authorize"
TOKEN_URL = ISSUER + "/api/accounts/oauth/token"
DISCOVERY_URL = ISSUER + "/.well-known/openid-configuration"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
DYNAMIC_CLIENT = "dynamic_agent_client"
APP_NAME = "atun"
CALLBACK_PATH = "/auth/callback"
PREFERRED_PORT = 1455
USAGE_URL = "https://chatgpt.com/settings/usage"
SKEW = 120                                    # refresh this many seconds before the access token expires
UNUSABLE_REFRESH = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired", "refresh_token_invalidated", "refresh_token_reused"}
# what the plan path does not accept (OpenAI's preview limitations): never sent
UNSUPPORTED_FIELDS = ("background", "conversation", "max_output_tokens", "max_tool_calls", "metadata", "moderation", "multi_agent", "prompt",
                      "prompt_cache_retention", "safety_identifier", "temperature", "top_logprobs", "top_p", "truncation", "user", "previous_response_id")


ELIGIBILITY = ("If OpenAI's page said \"A required permission is unavailable\", ChatGPT plan sign-in is not available for that workspace and plan: OpenAI requires "
               "Plus or Pro, and the workspace must allow it. Use your personal Plus/Pro workspace in ChatGPT, or choose the OpenAI API key option instead.")


class ChatGPTAuthError(RuntimeError):
    """The sign-in failed or has to be done again; the message says what to do."""


def creds_path() -> Path:
    return config_dir() / "chatgpt-oauth.json"


# ------------------------------------------------------------------ the stored sign-in
def load() -> dict:
    try:
        data = json.loads(creds_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(record: dict) -> None:
    """Atomic, owner-only. All token fields are written together (a rotated refresh token must never be separated from its access token)."""
    f = creds_path()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(record, indent=2))
    os.replace(tmp, f)


def signed_in() -> bool:
    r = load()
    return bool(r.get("client_id") and r.get("refresh_token"))


def account_label() -> str:
    return str(load().get("email") or "your ChatGPT account")


def host_id() -> str:
    """One stable, opaque id for this machine (urn:uuid, generated once): OpenAI asks for it at every sign-in."""
    h = saved_state("chatgpt_host_id")
    if not h:
        h = f"urn:uuid:{uuid.uuid4()}"
        save_state_values(chatgpt_host_id=h)
    return h


def chatgpt_mode() -> bool:
    """The openai provider runs on the ChatGPT sign-in (not an API key): chosen at sign-in, or forced with OPENAI_AUTH=chatgpt."""
    return os.environ.get("OPENAI_AUTH", "").lower() == "chatgpt" or saved_state("openai_auth") == "chatgpt"


# ------------------------------------------------------------------ small protocol helpers
def pkce() -> tuple:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def jwt_claims(token: str) -> dict:
    """The claims of a JWT, WITHOUT checking its signature: the ID token arrives straight from OpenAI's token endpoint over TLS, which OpenID Connect allows
    (the TLS server check stands in for the signature). issuer, audience, expiry and nonce ARE checked (check_id_token)."""
    try:
        body = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (IndexError, ValueError):
        raise ChatGPTAuthError("OpenAI sent an identity token atun cannot read") from None


def check_id_token(id_token: str, client_id: str, nonce: str, now: float) -> dict:
    c = jwt_claims(id_token)
    aud = c.get("aud")
    if c.get("iss") != ISSUER:
        raise ChatGPTAuthError("the identity token is not from OpenAI")
    if client_id not in (aud if isinstance(aud, list) else [aud]):
        raise ChatGPTAuthError("the identity token is for another app")
    if float(c.get("exp", 0)) <= now:
        raise ChatGPTAuthError("the identity token has already expired (is this computer's clock right?)")
    if nonce and c.get("nonce") != nonce:
        raise ChatGPTAuthError("the sign-in answer does not match the request (nonce)")
    if not c.get("sub"):
        raise ChatGPTAuthError("the identity token names no account")
    return c


SECRET_FIELDS = {"code", "code_verifier", "refresh_token", "token", "id_token_hint", "access_token", "id_token"}


def debug_on() -> bool:
    return os.environ.get("ATUN_DEBUG_AUTH", "").lower() not in ("", "0", "false", "no", "off")


def dbg(message: str) -> None:
    """ATUN_DEBUG_AUTH=1: what atun sends and what comes back, to stderr, with codes, verifiers and tokens replaced by their length. Safe to paste."""
    if debug_on():
        print(f"[atun debug] {message}", file=sys.stderr)


def shown(data: Dict[str, str]) -> str:
    return ", ".join(f"{k}=<{len(str(v))} chars>" if k in SECRET_FIELDS else f"{k}={v}" for k, v in data.items())


def post_form(url: str, data: Dict[str, str], opener: Callable = urllib.request.urlopen, timeout: float = 30) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json", "User-Agent": "atun"})
    dbg(f"POST {url}  {shown(data)}")
    try:
        with opener(req, timeout=timeout) as r:
            raw = r.read()
            dbg(f"-> HTTP {getattr(r, 'status', 200)}, {len(raw)} bytes")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read() or b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        err = body.get("error")
        code = err.get("code") if isinstance(err, dict) else err
        why = str(body.get("error_description") or (err.get("message") if isinstance(err, dict) else "") or body.get("message") or "")[:300]
        rid = e.headers.get("x-request-id") or e.headers.get("cf-ray") if e.headers else None
        dbg(f"-> HTTP {e.code}, body={raw[:600]!r}, request id={rid}")
        raise ChatGPTAuthError(f"OpenAI refused the request ({code or 'HTTP ' + str(e.code)})" + (f": {why}" if why else "") + (f" [request {rid}]" if rid else "")) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ChatGPTAuthError(f"could not reach OpenAI: {getattr(e, 'reason', e)}") from None


def get_json(url: str, token: str = "", opener: Callable = urllib.request.urlopen, timeout: float = 30) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with opener(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ChatGPTAuthError(f"OpenAI answered HTTP {e.code} for {urllib.parse.urlparse(url).path}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise ChatGPTAuthError(f"could not read {urllib.parse.urlparse(url).path} from OpenAI: {getattr(e, 'reason', e)}") from None


# ------------------------------------------------------------------ the loopback receiver
class Receiver:
    """Listens on 127.0.0.1 for the one redirect from OpenAI's sign-in page. It answers only that exact path, only to a Host of this machine, once."""

    def __init__(self, port: int = PREFERRED_PORT):
        outer = self
        self.params: Optional[Dict[str, str]] = None
        self.done = threading.Event()
        self.cancelled = False

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):                        # nothing about the request (it carries a one-time code) is ever printed
                pass

            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                host_ok = self.headers.get("Host", "") in (f"127.0.0.1:{outer.port}",)
                if url.path != CALLBACK_PATH or not host_ok or outer.done.is_set():
                    self.send_response(404)
                    self.end_headers()
                    return
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                outer.params = q
                ok = "error" not in q
                body = ("<!doctype html><meta charset=utf-8><title>atun</title><body style='font:16px system-ui;margin:3em'>"
                        + ("<h2>Signed in</h2><p>You can close this tab and go back to atun.</p>" if ok else "<h2>Not signed in</h2><p>Go back to atun.</p>")).encode()
                self.send_response(200)
                for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"), ("Content-Length", str(len(body)))):
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
                outer.done.set()

        try:
            self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        except OSError:                                        # the usual port is busy: only the port may differ between sign-ins
            self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.redirect_uri = f"http://127.0.0.1:{self.port}{CALLBACK_PATH}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "Receiver":
        self.thread.start()
        return self

    def wait(self, timeout: float, stop: Callable[[], bool] = lambda: False) -> Optional[Dict[str, str]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self.done.is_set():
            if stop():
                self.cancelled = True
                return None
            self.done.wait(0.25)
        return self.params if self.done.is_set() else None

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# ------------------------------------------------------------------ sign in
def authorize_url(saved: dict, receiver_uri: str, state: str, nonce: str, challenge: str) -> str:
    q = {"client_id": saved.get("client_id") or DYNAMIC_CLIENT, "ext_agent_host_id": host_id(), "response_type": "code", "redirect_uri": receiver_uri,
         "scope": SCOPES, "resource": RESOURCE, "state": state, "nonce": nonce, "code_challenge_method": "S256", "code_challenge": challenge}
    if not saved.get("client_id"):
        q["agent_name_hint"] = APP_NAME                           # first registration only; the user can still rename it before approving
    elif saved.get("id_token"):
        q["id_token_hint"] = saved["id_token"]                     # sign-in again as the same account: skips the account picker
    return AUTH_URL + "?" + urllib.parse.urlencode(q)


def _round(saved: dict, say: Callable[[str], None], opener: Optional[Callable[[str], bool]], timeout: float, stop: Callable[[], bool], port: int) -> tuple:
    """One trip to the browser: returns (callback parameters, verifier, nonce, redirect uri, issued client id). Raises ChatGPTAuthError when it cannot be trusted."""
    from atun.llm.login import hyperlink, open_page
    verifier, challenge = pkce()
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    rx = Receiver(port).start()
    try:
        url = authorize_url(saved, rx.redirect_uri, state, nonce, challenge)
        opened = (opener or open_page)(url)
        say("  Opened your browser on OpenAI's sign-in page: choose your ChatGPT account and approve atun." if opened else
            "  Could not open a browser from here. Open this address in a browser on THIS computer and approve atun:")
        say(f"    {hyperlink(url)}")
        hint = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("id_token_hint", [""])[0]
        dbg("authorize: " + urllib.parse.unquote(url.replace(hint, "<redacted>") if hint else url))
        say("  Waiting for you to finish in the browser (press Enter here, or Ctrl+C, to give up)...")
        got = rx.wait(timeout, stop)
    finally:
        rx.close()
    if got is None:
        raise ChatGPTAuthError(("cancelled. " if rx.cancelled else f"nothing came back from the browser in {int(timeout // 60) or 1} minute(s). ") + ELIGIBILITY)
    if got.get("state") != state:
        raise ChatGPTAuthError("the browser's answer was not for this sign-in (state): nothing was saved")
    if "error" in got:
        raise ChatGPTAuthError("you did not approve the sign-in" if got["error"] == "access_denied" else f"OpenAI refused the sign-in ({got['error']})")
    issued = got.get("client_id") or saved.get("client_id") or ""
    if not saved.get("client_id") and not issued.startswith("oaiapp_"):
        raise ChatGPTAuthError("OpenAI did not register atun (no client id came back): nothing was saved")
    if saved.get("client_id") and got.get("client_id") and got["client_id"] != saved["client_id"]:
        raise ChatGPTAuthError("OpenAI answered for a different app registration: nothing was saved")
    dbg(f"callback carried: {sorted(got)}; issued client id {issued}; authorize used {saved.get('client_id') or DYNAMIC_CLIENT}; redirect {rx.redirect_uri}")
    return got, verifier, nonce, rx.redirect_uri, issued


def login(say: Callable[[str], None] = print, opener: Optional[Callable[[str], bool]] = None, post: Callable = post_form, now: Callable[[], float] = time.time,
          timeout: float = 300, stop: Callable[[], bool] = lambda: False, port: int = PREFERRED_PORT) -> dict:
    """Browser sign-in. Returns the stored record. Raises ChatGPTAuthError with what to do when it cannot finish.

    The FIRST sign-in registers atun (client_id=dynamic_agent_client); OpenAI answers with the issued client id, which is saved AT ONCE: it is the registration, not
    the sign-in, and it must survive a failed exchange (a retry that registered anew every time got a new id each time and never got further). If OpenAI then
    refuses the code with invalid_grant, OpenAI's documented recovery is followed: discard that code and start a fresh authorization with the issued client id
    (a second approval in the browser), once."""
    saved = load()
    got = verifier = nonce = redirect = issued = None
    for attempt in (1, 2):
        got, verifier, nonce, redirect, issued = _round(saved, say, opener, timeout, stop, port)
        if not saved.get("client_id"):
            save({**saved, "client_id": issued, "ext_agent_host_id": host_id(), "registered_at": int(now())})         # the registration, kept
            saved = load()
        try:
            tok = post(TOKEN_URL, {"grant_type": "authorization_code", "client_id": issued, "code": got.get("code", ""), "code_verifier": verifier,
                                   "redirect_uri": redirect, "resource": RESOURCE})
            break
        except ChatGPTAuthError as e:
            if "invalid_grant" not in str(e):
                raise
            if attempt == 1:
                say("  OpenAI did not accept that first code. Now that atun is registered it asks for one more approval (OpenAI's documented recovery): "
                    "opening your browser again.")
                continue
            raise ChatGPTAuthError(f"{e}. You approved it twice, but OpenAI did not accept the sign-in code. {ELIGIBILITY} atun stays registered, so a later `atun login chatgpt` "
                                   f"starts from there (`ATUN_DEBUG_AUTH=1` shows what was sent).") from None
    scopes = str(tok.get("scope", "")).split()
    if PLAN_SCOPE not in scopes:
        raise ChatGPTAuthError("you are signed in to OpenAI, but your account has not enabled ChatGPT plan usage for apps: enable it in ChatGPT settings, "
                               "or use an OpenAI API key instead")
    claims = check_id_token(str(tok.get("id_token", "")), issued, nonce, now())
    if saved.get("subject") and saved["subject"] != claims["sub"] and saved.get("refresh_token"):
        say(f"  note: this is a different account from before ({saved.get('email', '?')}); the new one replaces it")
    record = {"email": claims.get("email", ""), "issuer": ISSUER, "subject": claims["sub"], "client_id": issued, "ext_agent_host_id": host_id(),
              "id_token": tok["id_token"], "access_token": tok["access_token"], "refresh_token": tok.get("refresh_token", ""), "token_type": tok.get("token_type", "Bearer"),
              "expires_in": int(tok.get("expires_in", 3600)), "expires_at": now() + int(tok.get("expires_in", 3600)), "scopes": scopes, "saved_at": int(now())}
    save(record)
    return record


# ------------------------------------------------------------------ using it
def access_token(post: Callable = post_form, now: Callable[[], float] = time.time) -> str:
    """A valid access token: the stored one while it has time left, else a refreshed one (the new refresh token replaces the old, together). Raises
    ChatGPTAuthError('sign in again') when the sign-in is gone."""
    rec = load()
    if not rec.get("refresh_token"):
        raise ChatGPTAuthError("not signed in to ChatGPT: run `atun login chatgpt`")
    if rec.get("access_token") and float(rec.get("expires_at", 0)) - SKEW > now():
        return rec["access_token"]
    lock = _lock()
    try:
        rec = load()                                           # another process may have refreshed while we waited for the lock
        if rec.get("access_token") and float(rec.get("expires_at", 0)) - SKEW > now():
            return rec["access_token"]
        try:
            tok = post(TOKEN_URL, {"grant_type": "refresh_token", "client_id": rec["client_id"], "refresh_token": rec["refresh_token"], "resource": RESOURCE})
        except ChatGPTAuthError as e:
            if any(code in str(e) for code in UNUSABLE_REFRESH):
                save({**rec, "access_token": "", "refresh_token": "", "expires_at": 0})          # keep the registration, drop what cannot be used any more
                raise ChatGPTAuthError("your ChatGPT sign-in has expired or was disconnected: run `atun login chatgpt` again") from None
            raise
        rec.update({"access_token": tok["access_token"], "refresh_token": tok.get("refresh_token") or rec["refresh_token"], "id_token": tok.get("id_token") or rec.get("id_token", ""),
                    "expires_in": int(tok.get("expires_in", 3600)), "expires_at": now() + int(tok.get("expires_in", 3600)),
                    "scopes": str(tok.get("scope", "")).split() or rec.get("scopes", []), "saved_at": int(now())})
        save(rec)
        return rec["access_token"]
    finally:
        _unlock(lock)


def _lock():
    """One refresh at a time across processes (the refresh token rotates: two racing refreshes would lose one)."""
    try:
        import fcntl
        creds_path().parent.mkdir(parents=True, exist_ok=True)
        fh = open(creds_path().with_suffix(".lock"), "w")
        fcntl.flock(fh, fcntl.LOCK_EX)
        return fh
    except (ImportError, OSError):
        return None


def _unlock(fh) -> None:
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass


def models(get: Callable = get_json, post: Callable = post_form, now: Callable[[], float] = time.time) -> List[str]:
    """The model ids this account can use through its plan."""
    data = get(RESOURCE + "/models", access_token(post, now))
    items = data.get("models") or data.get("data") or [] if isinstance(data, dict) else data
    out = []
    for m in items:
        if isinstance(m, dict) and m.get("visibility", "list") == "list":
            name = m.get("slug") or m.get("id")
            if name:
                out.append(str(name))
    return sorted(dict.fromkeys(out))


def logout(post: Callable = post_form, get: Callable = get_json) -> str:
    """Revoke the refresh token at OpenAI and forget the tokens here (the registration stays, so signing in again is quick).
    Returns '' when OpenAI confirmed, else a sentence telling the person to disconnect the app in ChatGPT settings."""
    rec = load()
    if not rec:
        return ""
    note = ""
    if rec.get("refresh_token"):
        try:
            endpoint = get(DISCOVERY_URL).get("revocation_endpoint") or ""
            if not endpoint:
                raise ChatGPTAuthError("no revocation endpoint")
            post(endpoint, {"token": rec["refresh_token"], "token_type_hint": "refresh_token", "client_id": rec.get("client_id", "")})
        except ChatGPTAuthError:
            note = "OpenAI could not be told to revoke it: remove atun under ChatGPT Settings > Apps if you want it disconnected there too."
    save({k: v for k, v in rec.items() if k not in ("access_token", "refresh_token", "id_token", "expires_at")})
    return note


# ------------------------------------------------------------------ the model client
def plan_llm(model: str, timeout: float = 300):
    """ChatOpenAI on the plan path: Responses API, `store: false`, `stream: true`, a token that refreshes itself, system text sent as `instructions`, and
    none of the fields the plan path rejects."""
    from langchain_openai import ChatOpenAI

    class ChatGPTPlan(ChatOpenAI):
        def _get_request_payload(self, input_, *, stop=None, **kwargs):
            payload = super()._get_request_payload(input_, stop=stop, **kwargs)
            items = payload.get("input")
            if isinstance(items, list):
                system = [i for i in items if isinstance(i, dict) and i.get("role") in ("system", "developer")]
                if system:
                    text = "\n\n".join(_text(i.get("content")) for i in system)
                    payload["instructions"] = (payload.get("instructions", "") + "\n\n" + text).strip()
                    payload["input"] = [i for i in items if i not in system]
            for k in UNSUPPORTED_FIELDS:
                payload.pop(k, None)
            payload["store"], payload["stream"] = False, True
            return payload

    return ChatGPTPlan(model=model, base_url=RESOURCE, api_key=access_token, use_responses_api=True, store=False, streaming=True, stream_usage=True,
                       timeout=timeout, max_retries=2)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
    return str(content or "")
