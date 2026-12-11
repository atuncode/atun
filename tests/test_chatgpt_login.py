"""Sign in with ChatGPT: the browser flow against a FAKE OpenAI (the real loopback listener, a fake token endpoint), token refresh and rotation, sign-out,
the request the plan path may send, and the setup/menu/doctor wiring. Nothing here touches the network or opens a browser."""
import base64
import json
import threading
import time
import urllib.parse
import urllib.request

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from atun.config import get_settings, save_state_values, saved_state
from atun.core.agent import provider_error_hint
from atun.llm import chatgpt, factory, login, setup_provider


def b64(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def id_token(aud="oaiapp_issued1", nonce="N", sub="user-1", email="me@example.com", exp=None, iss=chatgpt.ISSUER):
    return f"{b64({'alg': 'none'})}.{b64({'iss': iss, 'aud': aud, 'exp': exp or time.time() + 3600, 'nonce': nonce, 'sub': sub, 'email': email})}.sig"


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_CONFIG_DIR", str(tmp_path / "cfg"))
    for k in ("ATUN_PROVIDER", "ATUN_MODEL", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_AUTH"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(login.webbrowser, "open", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a test opened a real browser")))
    monkeypatch.setattr(login.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a test launched a program")))
    factory.reset_cache()


class FakeOpenAI:
    """What the browser does after the person approves, and what OpenAI's token endpoint answers."""

    def __init__(self, scope=chatgpt.SCOPES, issued="oaiapp_issued1", echo_client=True, deny=False, state=None):
        self.scope, self.issued, self.echo_client, self.deny, self.state = scope, issued, echo_client, deny, state
        self.posts, self.url = [], ""
        self.refresh_error = None
        self.n = 0

    def browser(self, url):                                   # the `opener`: GET the authorize URL's redirect_uri the way a browser would after approval
        self.url = url
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
        self.q = q
        cb = {"error": "access_denied", "state": q["state"]} if self.deny else {"code": "CODE123", "state": self.state or q["state"], **({"client_id": self.issued} if self.echo_client else {})}
        target = q["redirect_uri"] + "?" + urllib.parse.urlencode(cb)
        threading.Thread(target=lambda: urllib.request.urlopen(target, timeout=5).read(), daemon=True).start()
        return True

    def post(self, url, data, **kw):
        self.posts.append((url, dict(data)))
        if data.get("grant_type") == "authorization_code":
            self.n += 1
            return {"access_token": f"AT{self.n}", "refresh_token": f"RT{self.n}", "id_token": id_token(aud=data["client_id"], nonce=self.q["nonce"]), "token_type": "Bearer",
                    "expires_in": 3600, "scope": self.scope}
        if data.get("grant_type") == "refresh_token":
            if self.refresh_error:
                raise chatgpt.ChatGPTAuthError(f"OpenAI refused the request ({self.refresh_error})")
            self.n += 1
            return {"access_token": f"AT{self.n}", "refresh_token": f"RT{self.n}", "expires_in": 3600, "scope": self.scope}
        return {}


def sign_in(fake=None, **kw):
    fake = fake or FakeOpenAI()
    rec = chatgpt.login(lambda s: None, opener=fake.browser, post=fake.post, timeout=10, port=0, **kw)
    return fake, rec


def test_first_sign_in_registers_the_app_and_stores_the_issued_client_owner_only():
    fake, rec = sign_in()
    q = fake.q
    assert q["client_id"] == "dynamic_agent_client" and q["agent_name_hint"] == "atun" and q["ext_agent_host_id"].startswith("urn:uuid:")
    assert q["response_type"] == "code" and q["code_challenge_method"] == "S256" and q["resource"] == chatgpt.RESOURCE and "chatgpt.tokens.use.direct" in q["scope"]
    assert q["redirect_uri"].startswith("http://127.0.0.1:") and q["redirect_uri"].endswith("/auth/callback") and "localhost" not in q["redirect_uri"] and "id_token_hint" not in q
    url, data = fake.posts[0]
    assert url == chatgpt.TOKEN_URL and data["client_id"] == "oaiapp_issued1" and data["grant_type"] == "authorization_code"         # the ISSUED id, never dynamic_agent_client
    import hashlib
    assert base64.urlsafe_b64encode(hashlib.sha256(data["code_verifier"].encode()).digest()).rstrip(b"=").decode() == q["code_challenge"] and data["redirect_uri"] == q["redirect_uri"]
    assert rec["client_id"] == "oaiapp_issued1" and rec["email"] == "me@example.com" and rec["refresh_token"] == "RT1" and chatgpt.signed_in()
    assert oct(chatgpt.creds_path().stat().st_mode)[-3:] == "600" and not list(chatgpt.creds_path().parent.glob("*.tmp"))


def test_the_second_sign_in_reuses_the_registration_and_hints_the_account():
    sign_in()
    fake, _ = sign_in()
    q = fake.q
    assert q["client_id"] == "oaiapp_issued1" and "agent_name_hint" not in q and q.get("id_token_hint") and q["ext_agent_host_id"] == saved_state("chatgpt_host_id")


@pytest.mark.parametrize("kw,message", [
    ({"deny": True}, "did not approve"),
    ({"state": "WRONG"}, "not for this sign-in"),
    ({"echo_client": False}, "did not register"),
    ({"scope": "openid email offline_access"}, "plan usage"),
])
def test_a_sign_in_that_cannot_be_trusted_saves_nothing(kw, message):
    with pytest.raises(chatgpt.ChatGPTAuthError, match=message):
        sign_in(FakeOpenAI(**kw))
    rec = chatgpt.load()
    assert not chatgpt.signed_in() and not any(k in rec for k in ("access_token", "refresh_token", "id_token"))          # at most the registration (no tokens) is kept


def test_a_forged_or_stale_identity_token_is_refused():
    now = time.time()
    good = id_token(nonce="N")
    assert chatgpt.check_id_token(good, "oaiapp_issued1", "N", now)["sub"] == "user-1"
    for bad, why in ((id_token(iss="https://evil.test"), "not from OpenAI"), (id_token(aud="oaiapp_other"), "another app"), (id_token(exp=now - 5), "expired"), (id_token(nonce="X"), "nonce")):
        with pytest.raises(chatgpt.ChatGPTAuthError, match=why):
            chatgpt.check_id_token(bad, "oaiapp_issued1", "N", now)


def test_the_loopback_only_answers_its_own_path_once_and_to_this_machine():
    rx = chatgpt.Receiver(0).start()
    try:
        base = f"http://127.0.0.1:{rx.port}"
        for path in ("/", "/callback", "/auth/callback/x"):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + path, timeout=5)
            assert e.value.code == 404
        assert rx.wait(0.2) is None
        urllib.request.urlopen(base + "/auth/callback?code=c&state=s", timeout=5).read()
        assert rx.wait(2) == {"code": "c", "state": "s"}
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(base + "/auth/callback?code=again&state=s", timeout=5)               # a second answer is ignored
        assert rx.params == {"code": "c", "state": "s"}
    finally:
        rx.close()


def test_the_access_token_is_reused_until_it_nears_expiry_then_refreshed_with_the_rotated_token():
    fake, _ = sign_in()
    clock = [time.time()]
    assert chatgpt.access_token(fake.post, lambda: clock[0]) == "AT1" and len(fake.posts) == 1               # still fresh: no request
    clock[0] += 3600 - 60                                                                                    # inside the 2-minute margin
    assert chatgpt.access_token(fake.post, lambda: clock[0]) == "AT2"
    url, data = fake.posts[-1]
    assert data == {"grant_type": "refresh_token", "client_id": "oaiapp_issued1", "refresh_token": "RT1", "resource": chatgpt.RESOURCE}
    rec = chatgpt.load()
    assert rec["access_token"] == "AT2" and rec["refresh_token"] == "RT2"                                    # replaced TOGETHER: the old refresh token is gone


@pytest.mark.parametrize("code", sorted(chatgpt.UNUSABLE_REFRESH))
def test_an_unusable_refresh_token_signs_you_out_and_says_what_to_run(code):
    fake, _ = sign_in()
    fake.refresh_error = code
    with pytest.raises(chatgpt.ChatGPTAuthError, match="atun login chatgpt"):
        chatgpt.access_token(fake.post, lambda: time.time() + 7200)
    assert not chatgpt.signed_in() and chatgpt.load()["client_id"] == "oaiapp_issued1"                       # the registration is kept for a quick re-login


def test_a_temporary_failure_does_not_throw_the_sign_in_away():
    fake, _ = sign_in()
    fake.refresh_error = "temporarily_unavailable"
    with pytest.raises(chatgpt.ChatGPTAuthError, match="temporarily"):
        chatgpt.access_token(fake.post, lambda: time.time() + 7200)
    assert chatgpt.signed_in()


def test_model_list_keeps_the_ones_the_plan_lists():
    fake, _ = sign_in()
    data = {"models": [{"slug": "gpt-5", "display_name": "GPT-5", "visibility": "list"}, {"slug": "hidden-one", "visibility": "hide"}, {"slug": "gpt-5-mini", "visibility": "list"}]}
    seen = []
    assert chatgpt.models(lambda url, tok, **k: (seen.append((url, tok)), data)[1], fake.post) == ["gpt-5", "gpt-5-mini"] and seen[0] == (chatgpt.RESOURCE + "/models", "AT1")
    assert chatgpt.models(lambda url, tok, **k: {"data": [{"id": "x", "visibility": "list"}]}, fake.post) == ["x"]


def test_sign_out_revokes_at_openai_forgets_the_tokens_and_keeps_the_registration():
    fake, _ = sign_in()
    sent = []
    note = chatgpt.logout(lambda url, data, **k: sent.append((url, data)) or {}, lambda url, *a, **k: {"revocation_endpoint": "https://auth.openai.com/oauth/revoke"})
    assert note == "" and sent == [("https://auth.openai.com/oauth/revoke", {"token": "RT1", "token_type_hint": "refresh_token", "client_id": "oaiapp_issued1"})]
    rec = chatgpt.load()
    assert not chatgpt.signed_in() and "access_token" not in rec and rec["client_id"] == "oaiapp_issued1" and rec["ext_agent_host_id"]

    sign_in()
    note = chatgpt.logout(lambda *a, **k: (_ for _ in ()).throw(chatgpt.ChatGPTAuthError("down")), lambda *a, **k: {"revocation_endpoint": "x"})
    assert "ChatGPT Settings" in note and not chatgpt.signed_in()                                              # forgotten locally, and told how to finish it


def test_the_plan_request_has_what_openai_requires_and_nothing_it_rejects():
    sign_in()
    save_state_values(provider="openai", openai_auth="chatgpt")
    llm = factory.get_llm()
    payload = llm._get_request_payload([SystemMessage(content="be brief"), HumanMessage(content="hi")], temperature=0.2, max_output_tokens=50, user="u", top_p=0.5)
    assert payload["store"] is False and payload["stream"] is True and payload["instructions"] == "be brief"
    assert [i["role"] for i in payload["input"]] == ["user"]                                                  # system text went to `instructions`
    for k in chatgpt.UNSUPPORTED_FIELDS:
        assert k not in payload, k
    assert str(llm.openai_api_base).startswith("https://api.openai.com/v1") and llm.model_name == get_settings().model


def test_the_openai_provider_follows_the_sign_in_and_explains_when_it_is_gone():
    save_state_values(provider="openai", openai_auth="chatgpt")
    assert factory.is_openai_cloud() and factory.is_cloud_api()
    with pytest.raises(factory.LLMConfigError, match="atun login chatgpt"):
        factory.get_llm()


def test_setup_asks_how_to_sign_in_and_the_account_route_saves_provider_model_and_mode(monkeypatch, capsys):
    fake = FakeOpenAI()
    monkeypatch.setattr(chatgpt, "login", lambda say=print, **k: chatgpt.save({"client_id": "oaiapp_issued1", "refresh_token": "RT", "email": "me@example.com"}) or {"email": "me@example.com"})
    monkeypatch.setattr(chatgpt, "models", lambda *a, **k: ["gpt-4.1", "gpt-5-mini"])
    assert setup_provider.run_chatgpt_login() == 0
    assert saved_state("provider") == "openai" and saved_state("openai_auth") == "chatgpt" and saved_state("model_openai") == "gpt-5-mini" and saved_state("openai_base_url") == chatgpt.RESOURCE
    out = capsys.readouterr().out
    assert "me@example.com" in out and "your ChatGPT plan" in out and "chatgpt.com/settings/usage" in out and fake
    monkeypatch.setattr(chatgpt, "login", lambda *a, **k: (_ for _ in ()).throw(chatgpt.ChatGPTAuthError("you did not approve the sign-in")))
    assert setup_provider.run_chatgpt_login() == 1 and "did not approve" in capsys.readouterr().err


def test_the_choice_between_account_and_api_key(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    asked = []
    pick = lambda title, options, d: (asked.append(options), 0)[1]
    assert setup_provider._openai_how(setup_provider.getpass.getpass, pick) == "chatgpt" and "ChatGPT account" in asked[0][0] and "API key" in asked[0][1]
    assert setup_provider._openai_how(setup_provider.getpass.getpass, lambda *a: 1) == "key"
    assert setup_provider._openai_how(lambda q: "scripted", pick) == "key"                                      # no person at the terminal: the API-key path, as before
    monkeypatch.setenv("OPENAI_AUTH", "chatgpt")
    assert setup_provider._openai_how(lambda q: "", pick) == "chatgpt"


def test_status_logout_catalog_and_doctor_know_about_the_account_sign_in():
    assert dict((p, has) for p, _l, has in login.status())["openai"] is False
    sign_in()
    assert dict((p, has) for p, _l, has in login.status())["openai"] is True and login.has_login("chatgpt")
    from atun.cli.doctor import check_provider
    from atun.llm import catalog
    assert all(e.status == "signed in" for e in catalog.cloud_entries() if e.provider == "openai")
    save_state_values(provider="openai", openai_auth="chatgpt")
    row = next(r for r in check_provider() if r.name == "openai key")
    assert row.ok and "signed in with ChatGPT (me@example.com)" in row.detail
    assert login.logout("chatgpt") is True and not chatgpt.signed_in() and saved_state("openai_auth") == ""


def test_plan_errors_come_with_what_to_do():
    assert "chatgpt.com/settings/usage" in provider_error_hint("subscription_sharing_usage_limit_exceeded", "openai", "gpt-5")
    assert "Plus or Pro" in provider_error_hint("subscription_sharing_user_not_eligible (403)", "openai", "gpt-5")
    assert "atun login chatgpt" in provider_error_hint("ChatGPTAuthError: not signed in to ChatGPT: run `atun login chatgpt`", "openai", "gpt-5")


# ------------------------------------------------------------------ the reported failure: "signed in" shown for ChatGPT, then "Connection error"
def test_an_unconfigured_chatgpt_is_not_signed_in_and_never_aims_at_a_local_address(monkeypatch):
    from atun.llm import catalog
    monkeypatch.setattr("atun.llm.catalog.ollama.server_up", lambda url: False)
    monkeypatch.setattr("atun.llm.catalog.ollama.installed_offline", lambda: [])
    row = next(e for e in catalog.entries() if e.provider == "openai")
    assert row.status == "needs sign-in: pick it" and catalog.note(row) == "sign in"                       # NOT "signed in": nothing was ever signed in
    assert dict((p, has) for p, _l, has in login.status())["openai"] is False
    assert factory.openai_base_url() == "https://api.openai.com/v1" and factory.is_openai_cloud()
    save_state_values(provider="openai")
    with pytest.raises(factory.LLMConfigError, match="atun login chatgpt"):
        factory.get_llm()                                                                                  # a clear instruction, not a connection attempt


def test_a_local_openai_compatible_server_has_to_be_asked_for_and_then_needs_no_sign_in(monkeypatch):
    from atun.llm import catalog
    monkeypatch.setattr("atun.llm.catalog.ollama.server_up", lambda url: False)
    monkeypatch.setattr("atun.llm.catalog.ollama.installed_offline", lambda: [])
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:1234/v1")
    row = next(e for e in catalog.entries() if e.provider == "openai")
    assert row.status == "signed in" and not factory.is_openai_cloud()
    save_state_values(provider="openai")
    assert factory.get_llm().model_name and str(factory.get_llm().openai_api_base) == "http://localhost:1234/v1"


def test_model_then_chatgpt_with_nothing_configured_signs_in_first_and_uses_the_model_the_sign_in_chose(monkeypatch, tmp_path, capsys):
    """The exact steps of the report: /model, pick ChatGPT. It must start the sign-in, and then use the plan's model (not the row's default)."""
    from tests.test_login import run_repl_with
    calls = []

    def sign_in(provider, **kw):                                  # what the ChatGPT account sign-in leaves behind
        calls.append(provider)
        chatgpt.save({"client_id": "oaiapp_issued1", "refresh_token": "RT", "email": "me@example.com"})
        save_state_values(provider="openai", openai_auth="chatgpt", model_openai="gpt-5-mini", openai_base_url=chatgpt.RESOURCE)
        return 0
    monkeypatch.setattr("atun.llm.setup_provider.run_setup_provider", sign_in)
    assert run_repl_with(monkeypatch, tmp_path, ["/model chatgpt", "/exit"], tty=True) == 0
    out = capsys.readouterr().out
    assert calls == ["openai"] and "not signed in to OpenAI yet" in out
    assert "now using gpt-5-mini on OpenAI API" in out and "now using gpt-5 " not in out
    assert saved_state("provider") == "openai" and saved_state("model_openai") == "gpt-5-mini"


def test_if_the_sign_in_fails_nothing_is_switched(monkeypatch, tmp_path, capsys):
    from tests.test_login import run_repl_with
    monkeypatch.setattr("atun.llm.setup_provider.run_setup_provider", lambda *a, **k: 1)
    assert run_repl_with(monkeypatch, tmp_path, ["/model chatgpt", "/exit"], tty=True) == 0
    out = capsys.readouterr().out
    assert "now using" not in out and "not changed" in out and saved_state("provider") != "openai"


# ------------------------------------------------------------------ the live failure: "OpenAI refused the request (invalid_grant)" told us nothing
def http_error(code, body, headers=None):
    import io
    import urllib.error
    return urllib.error.HTTPError("https://auth.openai.com/x", code, "err", headers or {}, io.BytesIO(json.dumps(body).encode()))


def test_openais_own_reason_and_request_id_are_shown_when_it_refuses():
    def refuse(req, timeout=0):
        raise http_error(400, {"error": "invalid_grant", "error_description": "code_verifier does not match the code_challenge"}, {"x-request-id": "req_abc123"})
    with pytest.raises(chatgpt.ChatGPTAuthError) as e:
        chatgpt.post_form(chatgpt.TOKEN_URL, {"grant_type": "authorization_code"}, opener=refuse)
    msg = str(e.value)
    assert "invalid_grant" in msg and "code_verifier does not match" in msg and "req_abc123" in msg
    def nested(req, timeout=0):
        raise http_error(403, {"error": {"code": "subscription_sharing_user_not_eligible", "message": "plan not eligible"}})
    with pytest.raises(chatgpt.ChatGPTAuthError, match="subscription_sharing_user_not_eligible.*plan not eligible"):
        chatgpt.post_form(chatgpt.TOKEN_URL, {}, opener=nested)


def test_debug_mode_shows_what_was_sent_but_never_a_code_a_verifier_or_a_token(monkeypatch, capsys):
    monkeypatch.setenv("ATUN_DEBUG_AUTH", "1")
    seen = {}

    class R:
        status = 200

        def read(self):
            return b'{"access_token": "SECRETTOKEN"}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def ok(req, timeout=0):
        seen["body"] = req.data.decode()
        return R()
    chatgpt.post_form(chatgpt.TOKEN_URL, {"grant_type": "authorization_code", "client_id": "oaiapp_issued1", "code": "CODE123", "code_verifier": "VERIFIER_VALUE_XYZ",
                                          "redirect_uri": "http://127.0.0.1:1455/auth/callback", "resource": chatgpt.RESOURCE}, opener=ok)
    err = capsys.readouterr().err
    assert "client_id=oaiapp_issued1" in err and "redirect_uri=http://127.0.0.1:1455/auth/callback" in err and "code=<7 chars>" in err and "code_verifier=<18 chars>" in err
    assert "CODE123" not in err and "VERIFIER_VALUE_XYZ" not in err and "SECRETTOKEN" not in err
    assert "CODE123" in seen["body"]                                                                       # (and of course the real request does carry them)
    monkeypatch.delenv("ATUN_DEBUG_AUTH")
    chatgpt.post_form(chatgpt.TOKEN_URL, {"code": "X"}, opener=ok)
    assert capsys.readouterr().err == ""                                                                    # silent unless asked


def test_a_refused_code_says_what_to_do_and_how_to_get_more_detail():
    class Refusing(FakeOpenAI):
        def post(self, url, data, **kw):
            raise chatgpt.ChatGPTAuthError("OpenAI refused the request (invalid_grant): code already used [request req_9]")
    with pytest.raises(chatgpt.ChatGPTAuthError) as e:
        sign_in(Refusing())
    msg = str(e.value)
    assert "invalid_grant" in msg and "code already used" in msg and "req_9" in msg and "atun login chatgpt" in msg and "ATUN_DEBUG_AUTH=1" in msg
    assert not chatgpt.signed_in()


def test_the_startup_menu_describes_chatgpt_as_account_or_key_and_counts_an_account_sign_in(monkeypatch, capsys):
    from atun.ui import menus
    monkeypatch.setattr("builtins.input", lambda *a: "1")
    menus.choose_provider({})
    shown = capsys.readouterr().out
    line = next(ln for ln in shown.splitlines() if "ChatGPT (OpenAI)" in ln)
    assert "sign in with your ChatGPT account" in line and "needs your API key" not in line
    sign_in()
    monkeypatch.setattr("builtins.input", lambda *a: "1")
    menus.choose_provider({})
    assert "ChatGPT (OpenAI): signed in" in capsys.readouterr().out


# ------------------------------------------------------------------ the live failure, part 2: the registration was thrown away and every retry registered anew
class RejectsFirstCode(FakeOpenAI):
    """OpenAI as seen live: the code from the registration round is refused (invalid_grant); a fresh authorization with the issued client id works."""

    def __init__(self, rejections=1, **kw):
        super().__init__(**kw)
        self.rejections, self.opens = rejections, []

    def browser(self, url):
        self.opens.append(urllib.parse.parse_qs(urllib.parse.urlparse(url).query))
        return super().browser(url)

    def post(self, url, data, **kw):
        if data.get("grant_type") == "authorization_code" and self.rejections > 0:
            self.rejections -= 1
            self.posts.append((url, dict(data)))
            raise chatgpt.ChatGPTAuthError("OpenAI refused the request (invalid_grant) [request req_1]")
        return super().post(url, data, **kw)


def test_a_refused_first_code_is_followed_by_one_fresh_authorization_with_the_issued_client_id():
    fake = RejectsFirstCode()
    said = []
    rec = chatgpt.login(said.append, opener=fake.browser, post=fake.post, timeout=10, port=0)
    assert len(fake.opens) == 2
    first, second = fake.opens
    assert first["client_id"] == ["dynamic_agent_client"] and first["agent_name_hint"] == ["atun"]                     # round 1 registers
    assert second["client_id"] == ["oaiapp_issued1"] and "agent_name_hint" not in second and "id_token_hint" not in second       # round 2: the issued id, nothing else new
    assert second["ext_agent_host_id"] == first["ext_agent_host_id"] and second["state"] != first["state"] and second["code_challenge"] != first["code_challenge"]
    exchanges = [d for _u, d in fake.posts if d["grant_type"] == "authorization_code"]
    assert len(exchanges) == 2 and all(d["client_id"] == "oaiapp_issued1" for d in exchanges) and exchanges[0]["code_verifier"] != exchanges[1]["code_verifier"]
    assert rec["client_id"] == "oaiapp_issued1" and chatgpt.signed_in() and any("one more approval" in s for s in said)


def test_the_registration_survives_a_failed_exchange_so_a_retry_does_not_register_again():
    fake = RejectsFirstCode(rejections=2)
    with pytest.raises(chatgpt.ChatGPTAuthError, match="approved it twice"):
        chatgpt.login(lambda s: None, opener=fake.browser, post=fake.post, timeout=10, port=0)
    rec = chatgpt.load()
    assert rec["client_id"] == "oaiapp_issued1" and rec["ext_agent_host_id"] and not chatgpt.signed_in() and "refresh_token" not in rec   # registered, not signed in
    assert len(fake.opens) == 2                                                                                                       # never a third trip
    retry = RejectsFirstCode(rejections=0)
    chatgpt.login(lambda s: None, opener=retry.browser, post=retry.post, timeout=10, port=0)
    assert len(retry.opens) == 1 and retry.opens[0]["client_id"] == ["oaiapp_issued1"] and "agent_name_hint" not in retry.opens[0]    # starts from the saved registration
    assert chatgpt.signed_in()


def test_other_refusals_are_not_retried(monkeypatch):
    class Other(FakeOpenAI):
        def post(self, url, data, **kw):
            raise chatgpt.ChatGPTAuthError("OpenAI refused the request (invalid_client)")
    fake = Other()
    opens = []
    with pytest.raises(chatgpt.ChatGPTAuthError, match="invalid_client"):
        chatgpt.login(lambda s: None, opener=lambda u: opens.append(u) or fake.browser(u), post=fake.post, timeout=10, port=0)
    assert len(opens) == 1


def test_the_debug_line_for_the_authorize_url_is_readable_with_and_without_an_id_token_hint(monkeypatch, capsys):
    monkeypatch.setenv("ATUN_DEBUG_AUTH", "1")
    sign_in()
    err = capsys.readouterr().err
    line = next(ln for ln in err.splitlines() if ln.startswith("[atun debug] authorize:"))
    assert "client_id=dynamic_agent_client" in line and "<redacted>" not in line                              # nothing to hide the first time
    sign_in()
    line = next(ln for ln in capsys.readouterr().err.splitlines() if ln.startswith("[atun debug] authorize:"))
    assert "id_token_hint=<redacted>" in line and ".sig" not in line                                          # the account hint IS hidden the second time


# ------------------------------------------------------------------ live: "A required permission is unavailable. You can't continue with this workspace and plan."
def test_giving_up_the_wait_or_timing_out_explains_the_plan_requirement():
    class Silent(FakeOpenAI):
        def browser(self, url):                       # the person is stuck on OpenAI's page: no callback ever comes
            return True
    with pytest.raises(chatgpt.ChatGPTAuthError) as e:
        chatgpt.login(lambda s: None, opener=Silent().browser, post=Silent().post, timeout=10, stop=lambda: True, port=0)
    assert str(e.value).startswith("cancelled.") and "A required permission is unavailable" in str(e.value) and "Plus or Pro" in str(e.value) and "API key" in str(e.value)
    with pytest.raises(chatgpt.ChatGPTAuthError, match="nothing came back from the browser.*Plus or Pro"):
        chatgpt.login(lambda s: None, opener=Silent().browser, post=Silent().post, timeout=0.3, port=0)
    assert not chatgpt.signed_in()


def test_the_double_refusal_names_the_likely_reason_too():
    with pytest.raises(chatgpt.ChatGPTAuthError, match="approved it twice.*Plus or Pro"):
        chatgpt.login(lambda s: None, opener=RejectsFirstCode(rejections=2).browser, post=RejectsFirstCode(rejections=2).post, timeout=10, port=0)


def fake_openai_models(h):
    return {"data": [{"id": "gpt-5"}, {"id": "gpt-4.1"}]} if h.get("authorization") == "Bearer sk-good-123456789012345" else 401


def test_when_the_account_sign_in_fails_atun_offers_the_api_key_instead(monkeypatch, capsys):
    import io
    import urllib.error
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers_ = iter(["1", "y"])                                                   # 1 = ChatGPT account, then "use an API key instead? y"
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers_))
    monkeypatch.setattr(setup_provider, "run_chatgpt_login", lambda *a, **k: 1)     # the account sign-in fails (plan not eligible)
    monkeypatch.setattr("atun.llm.login.ask_for_key", lambda provider, ask, **k: "sk-good-123456789012345")

    def op(req, timeout=0):
        h = {k.lower(): v for k, v in req.header_items()}
        data = fake_openai_models(h)
        if isinstance(data, int):
            raise urllib.error.HTTPError(req.full_url, data, "e", {}, io.BytesIO(b"{}"))
        return io.BytesIO(json.dumps(data).encode())
    assert setup_provider.run_setup_provider("openai", opener=op) == 0
    assert saved_state("provider") == "openai" and saved_state("openai_auth") == "apikey" and saved_state("model_openai") == "gpt-5"
    from atun.config import keys_file
    assert "OPENAI_API_KEY=sk-good-123456789012345" in keys_file().read_text()


def test_declining_the_api_key_after_a_failed_account_sign_in_changes_nothing(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers_ = iter(["1", "n"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers_))
    monkeypatch.setattr(setup_provider, "run_chatgpt_login", lambda *a, **k: 1)
    monkeypatch.setattr("atun.llm.login.ask_for_key", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked for a key after the person said no")))
    assert setup_provider.run_setup_provider("openai") == 1
    assert saved_state("provider") != "openai"
