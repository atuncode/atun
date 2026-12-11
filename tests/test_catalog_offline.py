"""/model lists the local models that are on disk even while the Ollama server is stopped."""
import json

from atun.llm import catalog, ollama


def manifest(base, parts, sizes):
    f = base / "manifests" / "/".join(parts)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"layers": [{"size": s} for s in sizes]}))


def test_installed_offline_reads_ollama_manifests(tmp_path, monkeypatch):
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path))
    manifest(tmp_path, ["registry.ollama.ai", "library", "qwen3", "14b"], [1_000, 500])
    manifest(tmp_path, ["registry.ollama.ai", "someone", "tool", "latest"], [10])
    manifest(tmp_path, ["hf.co", "unsloth", "Qwen3-8B-GGUF", "Q4_K_M"], [7])
    assert ollama.installed_offline() == [("hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M", 7), ("qwen3:14b", 1500), ("someone/tool:latest", 10)]


def test_no_models_dir_is_just_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path / "nothing"))
    assert ollama.installed_offline() == []


def test_model_list_shows_local_models_while_the_server_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path))
    manifest(tmp_path, ["registry.ollama.ai", "library", "qwen3", "14b"], [2_000_000_000])
    monkeypatch.setattr(ollama, "server_up", lambda url: False)
    rows = catalog.entries(have_key=True)
    local = [e for e in rows if e.where == "local"]
    assert [e.name for e in local] == ["qwen3:14b"] and "Ollama stopped" in local[0].status and local[0].key == "local:qwen3:14b"
    assert catalog.find("local", rows).name == "qwen3:14b" and catalog.find("1", rows).where == "local"       # selectable by number and by `local`


def test_with_the_server_up_the_servers_list_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path))
    manifest(tmp_path, ["registry.ollama.ai", "library", "disk-only", "x"], [1])
    monkeypatch.setattr(ollama, "server_up", lambda url: True)
    monkeypatch.setattr(ollama, "list_models", lambda url: [("served", 3_000_000_000)])
    monkeypatch.setattr(ollama, "loaded_names", lambda url: ["served"])
    local = [e for e in catalog.entries() if e.where == "local"]
    assert [(e.name, e.status) for e in local] == [("served", "loaded")]
