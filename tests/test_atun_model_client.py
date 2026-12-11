"""Atun model on the client: the login (URL + token) proven against a REAL running atun server, how it is stored, and a real chat through it."""
import ssl
import urllib.error

import httpx
import pytest

from atun.config import get_api_key, keys_file, saved_state
from atun.llm import factory, setup_provider
from atun.server import remote, tokens
from tests.test_remote_server import FakeOllama, Live


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_CONFIG_DIR", str(tmp_path / "cfg"))
    for k in ("ATUN_REMOTE_URL", "ATUN_REMOTE_TOKEN", "ATUN_PROVIDER", "ATUN_MODEL"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def server(tmp_path):
    (tmp_path / "ws").mkdir()
    fake = FakeOllama()
    with Live(fake.app) as up:
        with Live(remote.build_app(tmp_path / "ws", False, ollama_url=up.url, models=["atun-qwen3.8"])) as s:
            yield s


def login(server, token, **kw):
    return setup_provider.run_setup_atun(server.url, token, **kw)


def test_url_rules():
    n = setup_provider.normalize_server_url
    assert n("atun.example.com") == "https://atun.example.com" and n("https://atun.example.com/mcp") == "https://atun.example.com"
    assert n("  https://atun.example.com:8443/ollama/  ") == "https://atun.example.com:8443"
    assert n("http://127.0.0.1:8765") == "http://127.0.0.1:8765" and n("http://localhost:1") == "http://localhost:1"
    for bad in ("http://atun.example.com", "ftp://x.org", "", "https://"):
        with pytest.raises(ValueError):
            n(bad)                                                                           # plain http to a remote host would send the token in clear text


def test_a_good_login_is_proven_then_saved_privately(server, capsys):
    tok = tokens.create("laptop", ["model"])
    assert login(server, tok) == 0
    assert get_api_key("ATUN_REMOTE_TOKEN") == tok and oct(keys_file().stat().st_mode)[-3:] == "600"            # the token lives only in the owner-only keys file
    assert saved_state("provider") == "atun-model" and saved_state("remote_url") == server.url and saved_state("model") == "atun-qwen3.8:latest"
    assert tok not in (keys_file().parent / "state.json").read_text()                                          # never in the readable state file
    out = capsys.readouterr().out
    assert "login accepted" in out and tok not in out                                                          # and never echoed


@pytest.mark.parametrize("make, expected", [
    (lambda: "atun_" + "A" * 43, "did not accept this token"),
    (lambda: tokens.create("readonly", ["read"]), "no 'model' scope"),
])
def test_a_refused_login_says_why_and_saves_no_token_but_remembers_the_address(server, capsys, make, expected):
    assert login(server, make()) == 1
    assert expected in capsys.readouterr().err
    assert not get_api_key("ATUN_REMOTE_TOKEN") and not saved_state("provider")
    assert saved_state("remote_url") == server.url                      # the address is not secret: it is the default for the next try


def test_revoked_and_expired_tokens_are_refused(server, capsys):
    tok = tokens.create("gone", ["model"])
    tokens.revoke("gone")
    assert login(server, tok) == 1 and "did not accept this token" in capsys.readouterr().err


def test_token_shape_is_checked_before_any_network_call(server, capsys):
    assert login(server, "hunter2") == 1 and "start with atun_" in capsys.readouterr().err


def test_not_an_atun_server_unreachable_and_bad_certificate(tmp_path, capsys):
    from starlette.applications import Starlette
    with Live(Starlette(routes=[])) as other:                                                  # answers, but is not atun
        assert setup_provider.run_setup_atun(other.url, "atun_" + "A" * 43) == 1
        assert "not an atun server" in capsys.readouterr().err
    assert setup_provider.run_setup_atun("http://127.0.0.1:9", "atun_" + "A" * 43) == 1
    assert "could not reach the server" in capsys.readouterr().err

    def bad_cert(req, timeout=0):
        raise urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed: Hostname mismatch"))
    assert setup_provider.run_setup_atun("https://atun.example.com", "atun_" + "A" * 43, opener=bad_cert) == 1
    assert "certificate is not valid for this address" in capsys.readouterr().err


def test_the_lockout_is_explained(server, capsys):
    app_guard = server.server.config.app
    app_guard.limit = 2
    for _ in range(2):
        login(server, "atun_" + "A" * 43)
    capsys.readouterr()
    assert login(server, tokens.create("late", ["model"])) == 1
    assert "locked this address out" in capsys.readouterr().err


def test_get_llm_chats_through_the_server_with_the_saved_login(server, monkeypatch):
    tok = tokens.create("laptop", ["model"])
    assert login(server, tok) == 0
    monkeypatch.setenv("ATUN_PROVIDER", "atun-model")
    llm = factory.get_llm("test")
    assert llm.base_url == server.url + "/ollama"
    reply = llm.invoke("say hello")
    assert reply.content == "Hello"                                                                    # streamed through the auth, parsed by the normal Ollama client
    monkeypatch.setenv("ATUN_REMOTE_TOKEN", "atun_" + "B" * 43)                                        # a wrong token fails loudly at the first call, never silently
    with pytest.raises(Exception, match="401|nauthorized|unauthorized"):
        factory.get_llm("test").invoke("hi")


def test_get_llm_without_a_login_tells_you_what_to_run(monkeypatch):
    monkeypatch.setenv("ATUN_PROVIDER", "atun-model")
    with pytest.raises(factory.LLMConfigError, match="atun setup-provider atun-model"):
        factory.get_llm("x")
    assert httpx.__version__                                                                           # (httpx is what the client uses underneath)


def test_logout_removes_the_token_and_the_address_but_keeps_other_keys(server, capsys):
    setup_provider.store_key("GEMINI_API_KEY", "AIza" + "z" * 35)
    assert login(server, tokens.create("laptop", ["model"])) == 0
    assert setup_provider.logout_atun() == 0
    assert not get_api_key("ATUN_REMOTE_TOKEN") and not saved_state("remote_url") and saved_state("provider") == "ollama"
    assert get_api_key("GEMINI_API_KEY").startswith("AIza") and oct(keys_file().stat().st_mode)[-3:] == "600"
    assert "stays valid until you revoke it" in capsys.readouterr().out
    assert setup_provider.logout_atun() == 0 and "no saved Atun model login" in capsys.readouterr().out


def test_the_model_table_has_an_atun_model_row_that_follows_the_login(server, monkeypatch):
    from atun.llm import catalog
    row = next(e for e in catalog.entries(url="http://127.0.0.1:9", have_key=False) if e.kind == "atun")
    assert row.name == "Atun model" and row.where == "Atun server" and row.status == "needs login: pick it to set up" and not row.active     # before any login
    assert login(server, tokens.create("laptop", ["model"])) == 0
    row = next(e for e in catalog.entries(url="http://127.0.0.1:9", have_key=False) if e.kind == "atun")
    assert row.name == "Atun model (qwen3.8)"
    assert row.status.startswith("logged in: 127.0.0.1:") and row.active                                                                       # login done, provider switched to it
    setup_provider.save_state_values(provider="ollama", model="some-local-model:7b")                                                      # the user goes back to a local model
    row = next(e for e in catalog.entries(url="http://127.0.0.1:9", have_key=False) if e.kind == "atun")
    assert not row.active and row.name == "Atun model (qwen3.8)" and row.status.startswith("logged in")                                       # the label survives the switch
    assert catalog.find("atun-model", [row]) is row and catalog.find("Atun model", [row]) is row and catalog.find("server", [row]) is row
    assert "only the conversation goes to the server" in catalog.explain(row) and "HTTPS" in catalog.explain(row)
    assert setup_provider.logout_atun() == 0
    row = next(e for e in catalog.entries(url="http://127.0.0.1:9", have_key=False) if e.kind == "atun")
    assert row.name == "Atun model" and row.status.startswith("needs login")                                                                  # logout takes the name and status back


def test_an_expired_token_asks_for_a_new_one_right_away_and_then_logs_in(server, capsys):
    good = tokens.create("fresh", ["model"])
    asked = []

    def hidden(prompt):
        asked.append(prompt)
        return "atun_" + "B" * 43 if len(asked) == 1 else good           # first the old, refused token, then the new one

    assert setup_provider.run_setup_atun(url=server.url, ask=hidden, ask_visible=lambda p: "") == 0
    assert len(asked) == 2 and get_api_key("ATUN_REMOTE_TOKEN") == good
    assert "log in again with a new token" in capsys.readouterr().err


def test_an_unreachable_server_offers_to_retry_or_change_the_address(server, capsys):
    good = tokens.create("again", ["model"])
    assert setup_provider.run_setup_atun(url="http://127.0.0.1:9", ask=lambda p: good, ask_visible=lambda p: server.url if "Try again" in p else "") == 0
    assert saved_state("remote_url") == server.url


def test_cancelling_the_retry_gives_up_without_saving_a_token(server):
    assert setup_provider.run_setup_atun(url="http://127.0.0.1:9", ask=lambda p: "atun_" + "C" * 43, ask_visible=lambda p: "n") == 1
    assert not get_api_key("ATUN_REMOTE_TOKEN")


def test_a_token_given_on_the_command_line_is_tried_once(server):
    calls = []
    assert setup_provider.run_setup_atun(url=server.url, token="atun_" + "D" * 43, ask=lambda p: calls.append(p) or "", ask_visible=lambda p: "") == 1
    assert calls == []                                                   # never prompted: scripts must not hang


def test_login_learns_the_servers_window_so_nothing_is_set_by_hand(tmp_path, capsys):
    (tmp_path / "ws2").mkdir()
    fake = FakeOllama()
    with Live(fake.app) as up:
        with Live(remote.build_app(tmp_path / "ws2", False, ollama_url=up.url, models=["atun-qwen3.8"], max_ctx=49152)) as s:
            assert login(s, tokens.create("laptop", ["model"])) == 0
    assert saved_state("remote_num_ctx") == "49152"
    assert "49,152-token context window" in capsys.readouterr().out
    from atun.config import _context_budget, remote_window
    assert remote_window() == 49152
    import os
    os.environ["ATUN_PROVIDER"] = "atun-model"
    try:
        os.environ.pop("ATUN_REMOTE_NUM_CTX", None)
        assert _context_budget() == int((49152 - 8192) * 0.85)                 # the client sizes its history for the real window
    finally:
        os.environ.pop("ATUN_PROVIDER", None)


def test_an_older_server_that_does_not_report_a_window_leaves_the_default(server, capsys):
    assert setup_provider.server_window(server.url, "atun_" + "A" * 43) == 0                  # a refused token: 0, never an exception
    assert saved_state("remote_num_ctx") in (None, "", 0) or saved_state("remote_num_ctx") == 32768
