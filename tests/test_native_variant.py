import subprocess

from atun.cli import doctor
from atun.llm import ollama as ol

BASE = "hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:UD-Q3_K_XL"


def test_only_models_that_need_it_are_flagged():
    assert ol.native_renderer_for(BASE) == "qwen3-coder"
    assert ol.native_renderer_for("qwen3-coder:30b") == "qwen3-coder"
    assert ol.native_renderer_for("hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M") is None
    assert ol.native_renderer_for("llama3.1:8b") is None


def test_variant_names_are_safe_and_stable():
    n = ol.variant_name(BASE)
    assert n == "atun-qwen3-coder-30b-a3b-instruct-gguf-ud-q3_k_xl" and ol.variant_name(BASE) == n
    assert ol.variant_name("Weird Name/With Spaces:Tag!") == "atun-with-spaces-tag"


def fake_info(monkeypatch, table):
    monkeypatch.setattr(ol, "model_info", lambda url, m: table.get(m, {}))
    monkeypatch.setattr(ol, "list_models", lambda url: [(n, 1) for n in table])


BLOB = "FROM /home/u/.ollama/models/blobs/sha256-69cd7578d77d"          # what `ollama show` really prints (not the name)


def test_has_native_tools_reads_the_modelfile(monkeypatch):
    fake_info(monkeypatch, {BASE: {"modelfile": BLOB}, "v": {"modelfile": BLOB + "\nRENDERER qwen3-coder"}})
    assert not ol.has_native_tools("u", BASE) and ol.has_native_tools("u", "v")
    assert ol.has_native_tools("u", "llama3.1:8b")                       # models that need nothing count as fine


def test_find_native_variant_matches_the_parent_model(monkeypatch):
    fake_info(monkeypatch, {BASE: {"modelfile": BLOB},
                            "mine": {"modelfile": BLOB + "\nRENDERER qwen3-coder\nPARSER qwen3-coder"},
                            "other": {"modelfile": "FROM /other/blob\nRENDERER qwen3-coder"},          # different weights
                            "plain-copy": {"modelfile": BLOB}})                                         # same weights, no renderer
    assert ol.find_native_variant("u", BASE) == "mine"
    fake_info(monkeypatch, {BASE: {"modelfile": BLOB}, "plain-copy": {"modelfile": BLOB}})
    assert ol.find_native_variant("u", BASE) is None
    fake_info(monkeypatch, {})
    assert ol.find_native_variant("u", BASE) is None                                                    # unknown base


def test_create_native_variant_writes_the_right_modelfile(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        seen["modelfile"] = open(cmd[cmd.index("-f") + 1]).read()
        return subprocess.CompletedProcess(cmd, 0, "success", "")
    monkeypatch.setattr(ol.shutil, "which", lambda n: "/usr/bin/ollama")
    monkeypatch.setattr(ol.subprocess, "run", run)
    msgs = []
    name = ol.create_native_variant(BASE, msgs.append)
    assert name == ol.variant_name(BASE) and seen["cmd"][:3] == ["/usr/bin/ollama", "create", name]
    assert seen["modelfile"] == f"FROM {BASE}\nRENDERER qwen3-coder\nPARSER qwen3-coder\n"


def test_create_native_variant_failures_are_reported_not_raised(monkeypatch):
    monkeypatch.setattr(ol.shutil, "which", lambda n: "/usr/bin/ollama")
    monkeypatch.setattr(ol.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "no space left"))
    msgs = []
    assert ol.create_native_variant(BASE, msgs.append) is None and "no space left" in msgs[-1]
    assert ol.create_native_variant("llama3.1:8b", msgs.append) is None           # nothing to create
    monkeypatch.setattr(ol.shutil, "which", lambda n: None)
    assert ol.create_native_variant(BASE, msgs.append) is None                    # ollama binary missing


def test_ensure_ready_switches_to_an_existing_variant(monkeypatch):
    table = {BASE: {"modelfile": BLOB}, "mine": {"modelfile": BLOB + "\nRENDERER qwen3-coder"}}
    fake_info(monkeypatch, table)
    monkeypatch.setenv("ATUN_MODEL", BASE)
    monkeypatch.setenv("ATUN_PROVIDER", "ollama")
    monkeypatch.setattr(ol, "server_up", lambda url: True)
    monkeypatch.setattr(ol, "has_model", lambda url, m: True)
    monkeypatch.setattr(ol, "loaded_info", lambda url, m: {"gb": 15.5, "gpu_pct": 100, "ctx": 16384})
    msgs = []
    assert ol.ensure_ready(msgs.append)
    import os
    assert os.environ["ATUN_MODEL"] == "mine" and any("real tool calls" in m for m in msgs)


def test_doctor_reports_native_state(monkeypatch):
    monkeypatch.setenv("ATUN_MODEL", BASE)
    monkeypatch.setenv("ATUN_PROVIDER", "ollama")
    monkeypatch.setattr(ol, "server_up", lambda url: True)
    monkeypatch.setattr(ol, "has_model", lambda url, m: True)
    monkeypatch.setattr(ol, "loaded_info", lambda url, m: None)
    monkeypatch.setattr(ol, "model_info", lambda url, m: {"capabilities": ["tools"], "modelfile": f"FROM {BASE}"})
    monkeypatch.setattr(ol, "find_native_variant", lambda url, m: None)
    row = next(r for r in doctor.check_model() if r.name == "native tool calls")
    assert not row.ok and "setup-model" in row.hint and "prints tool calls as text" in row.detail
    monkeypatch.setattr(ol, "find_native_variant", lambda url, m: "mine")
    row = next(r for r in doctor.check_model() if r.name == "native tool calls")
    assert row.ok and "mine" in row.detail


def test_every_command_uses_the_saved_model_unless_overridden(monkeypatch):
    import json

    from atun.config import DEFAULT_MODEL, config_dir, get_settings
    monkeypatch.delenv("ATUN_MODEL", raising=False)
    assert get_settings().model == DEFAULT_MODEL                                   # nothing saved yet
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "state.json").write_text(json.dumps({"mode": "auto", "model": "my-saved-model"}))
    assert get_settings().model == "my-saved-model"                                # doctor / eval / ask agree with the REPL
    monkeypatch.setenv("ATUN_MODEL", "explicit")
    assert get_settings().model == "explicit"                                      # the environment still wins
    (config_dir() / "state.json").write_text("{broken")
    monkeypatch.delenv("ATUN_MODEL")
    assert get_settings().model == DEFAULT_MODEL                                   # a corrupt file never breaks startup
