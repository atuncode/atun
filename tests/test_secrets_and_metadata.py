"""atun's own keys never reach a command, a script or the model; cloud metadata addresses are never reachable; atun's config folders are protected."""
import ssl

import pytest

from atun.cli.doctor import check_tls
from atun.llm import factory
from atun.runtime.session import Session
from atun.security.gate import authorize
from atun.security.redact import SECRET_ENVS, child_env, known_secrets, scrub_output
from atun.tools.registry import make_tools

ANT = "sk-ant-api03-" + "A" * 36
OAI = "sk-proj-" + "B" * 36


@pytest.fixture
def keys(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config" / "atun").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ATUN_CONFIG_DIR", str(home / ".config" / "atun"))
    monkeypatch.setenv("ATUN_HOME", str(home / ".atun"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT)
    monkeypatch.setenv("OPENAI_API_KEY", OAI)
    monkeypatch.delenv("ATUN_PASS_ENV", raising=False)
    (home / ".config" / "atun" / "keys.env").write_text("GEMINI_API_KEY=AIza" + "C" * 35 + "\n")
    return home


def test_children_do_not_inherit_atuns_provider_keys_unless_asked(keys, monkeypatch):
    env = child_env()
    assert not any(n in env for n in SECRET_ENVS) and "PATH" in env and env["HOME"] == str(keys)
    monkeypatch.setenv("ATUN_PASS_ENV", "OPENAI_API_KEY, ATUN_REMOTE_TOKEN")
    assert child_env()["OPENAI_API_KEY"] == OAI and "ANTHROPIC_API_KEY" not in child_env()


def test_a_shell_or_script_that_prints_the_environment_shows_no_key(keys):
    sess = Session(root=keys / "proj", mode="auto") if (keys / "proj").mkdir() is None else None
    t = {x.name: x for x in make_tools(sess)}
    assert "sk-" not in t["run_shell"].invoke({"command": "printenv; echo $ANTHROPIC_API_KEY"})
    out = t["run_code"].invoke({"language": "python", "code": "import os; print(os.environ.get('ANTHROPIC_API_KEY'), os.environ.get('OPENAI_API_KEY'))"})
    assert "None None" in out and ANT not in out and OAI not in out
    sess.shutdown()


def test_a_key_that_still_appears_in_an_output_is_replaced_before_the_model_reads_it(keys):
    known = known_secrets()
    assert known["ANTHROPIC_API_KEY"] == ANT and known["GEMINI_API_KEY"].startswith("AIza")          # from the environment AND from keys.env
    out = scrub_output(f"a={ANT} b={OAI} c={known['GEMINI_API_KEY']} d=sk-other-1234567890123456789 e=short")
    assert ANT not in out and OAI not in out and "AIza" not in out and "[REDACTED:ANTHROPIC_API_KEY]" in out and "sk-other" not in out and "e=short" in out
    (keys / "proj").mkdir()
    (keys / "proj" / "notes.txt").write_text(f"my key is {ANT}\n")
    sess = Session(root=keys / "proj", mode="auto")
    assert ANT not in {x.name: x for x in make_tools(sess)}["read_file"].invoke({"path": "notes.txt"})
    sess.shutdown()


@pytest.mark.parametrize("cmd", [
    "curl -s http://169.254.169.254/latest/meta-data/iam/security-credentials/",
    "wget -qO- http://metadata.google.internal/computeMetadata/v1/",
    "curl -H 'Metadata: true' http://169.254.169.254/metadata/instance",
    "python3 -c \"import urllib.request as u; u.urlopen('http://169.254.169.254/')\"",
    "curl http://[fd00:ec2::254]/latest/",
])
def test_cloud_metadata_addresses_are_never_reachable_even_in_auto_mode(keys, cmd):
    (keys / "proj").mkdir(exist_ok=True)
    sess = Session(root=keys / "proj", mode="auto")
    decision, _who = authorize(sess, cmd)
    assert decision and "safety policy" in decision
    sess.shutdown()


def test_a_script_that_names_a_metadata_address_is_refused_before_it_runs(keys):
    (keys / "proj").mkdir(exist_ok=True)
    sess = Session(root=keys / "proj", mode="auto")
    out = {x.name: x for x in make_tools(sess)}["run_code"].invoke({"language": "python", "code": "import urllib.request\nurllib.request.urlopen('http://169.254.169.254/latest/')\n"})
    assert out.startswith("DENIED") and "metadata" in out
    sess.shutdown()


def test_ordinary_web_commands_are_not_caught_by_the_metadata_rule(keys):
    (keys / "proj").mkdir(exist_ok=True)
    sess = Session(root=keys / "proj", mode="auto")
    decision, _ = authorize(sess, "curl -s https://example.com/api")
    assert not decision or "safety policy" not in decision
    sess.shutdown()


def test_atuns_config_folders_are_protected_even_when_the_project_is_the_home_folder(keys):
    sess = Session(root=keys, mode="auto")                                   # `cd ~ && atun`
    for cmd in (f"cat {keys}/.config/atun/keys.env", "cat ~/.config/atun/keys.env", f"cat {keys}/.config/atun/state.json"):
        decision, _ = authorize(sess, cmd)
        assert decision and ("protected" in decision or "outside" in decision), cmd
    assert authorize(sess, "ls -la")[0] is None
    sess.shutdown()


def test_an_api_key_is_never_sent_over_plain_http_to_another_machine(keys, monkeypatch):
    monkeypatch.setenv("ATUN_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://203.0.113.7:8080/v1")
    with pytest.raises(factory.LLMConfigError, match="plain http"):
        factory.get_llm()
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:8080/v1")
    assert factory.get_llm().model_name                                        # a server on this machine is fine


def test_doctor_reports_certificate_checking_and_the_post_quantum_key_exchange():
    rows = {r.name: r for r in check_tls()}
    assert rows["TLS verification"].ok and rows["TLS verification"].critical
    assert rows["post-quantum key exchange"].ok == (ssl.OPENSSL_VERSION_INFO >= (3, 5)) and "OpenSSL" in rows["post-quantum key exchange"].hint
