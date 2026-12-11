"""GPU awareness: NVIDIA gets CUDA + a sized context + the 30B coder; AMD/none keep exactly the Vulkan setup that is in use today."""
import subprocess

import pytest

from atun import gpu
from atun.config import _context_budget, get_settings
from atun.gpu import GPU
from atun.llm import ollama

RTX = GPU("nvidia", "NVIDIA RTX PRO 4500 Blackwell", 32623, 0)        # the card from the user's nvidia-smi


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for k in ("ATUN_GPU", "ATUN_MODEL", "ATUN_NUM_CTX", "ATUN_CONTEXT_TOKENS", "ATUN_OLLAMA_VULKAN", "OLLAMA_VULKAN", "OLLAMA_FLASH_ATTENTION", "ATUN_PROVIDER"):
        monkeypatch.delenv(k, raising=False)
    gpu.reset()
    yield
    gpu.reset()


def force(monkeypatch, g):
    monkeypatch.setattr(gpu, "_nvidia", lambda: g if g.vendor == "nvidia" else None)
    monkeypatch.setattr(gpu, "_amd", lambda: g if g.vendor == "amd" else None)
    gpu.reset()


def test_nvidia_smi_output_is_parsed(monkeypatch):
    out = "NVIDIA RTX PRO 4500 Blackwell, 32623, 12\n"
    monkeypatch.setattr(gpu.shutil, "which", lambda n: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(gpu.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    g = gpu._nvidia()
    assert g == GPU("nvidia", "NVIDIA RTX PRO 4500 Blackwell", 32623, 12) and "32 GB" in gpu.describe(g)
    two = "A, 24000, 0\nB, 24000, 0\n"
    monkeypatch.setattr(gpu.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, two, ""))
    assert gpu._nvidia().vram_mb == 48000                                      # a model is split across the cards
    monkeypatch.setattr(gpu.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 9, "", "boom"))
    assert gpu._nvidia() is None
    monkeypatch.setattr(gpu.shutil, "which", lambda n: None)
    assert gpu._nvidia() is None


def test_profile_by_vram():
    p = gpu.profile(RTX)
    assert p.model == "qwen3-coder:30b" and p.num_ctx == 65536 and "q8_0" in p.note
    assert gpu.profile(GPU("nvidia", "x", 49152)).num_ctx == 131072
    assert gpu.profile(GPU("nvidia", "x", 24564)).num_ctx == 16384 and gpu.profile(GPU("nvidia", "x", 24564)).model == "qwen3-coder:30b"
    assert gpu.profile(GPU("nvidia", "x", 16376)).model == "qwen3:14b"
    assert gpu.profile(GPU("amd", "card1", 4096)) is None and gpu.profile(GPU("none")) is None


def test_ollama_env_nvidia_uses_cuda_and_amd_keeps_vulkan():
    n = gpu.ollama_env(RTX, environ={})
    assert n == {"OLLAMA_FLASH_ATTENTION": "1", "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1", "OLLAMA_KV_CACHE_TYPE": "q8_0"} and "OLLAMA_VULKAN" not in n
    assert gpu.ollama_env(GPU("amd", "card1", 4096), environ={}) == {"OLLAMA_VULKAN": "1"}
    assert gpu.ollama_env(GPU("none"), environ={}) == {"OLLAMA_VULKAN": "1"}                 # exactly what atun did before
    assert gpu.ollama_env(RTX, environ={"OLLAMA_FLASH_ATTENTION": "0"}).get("OLLAMA_FLASH_ATTENTION") is None       # the user's own setting wins
    assert gpu.ollama_env(GPU("amd", "c", 1), environ={"OLLAMA_VULKAN": "0"}) == {}
    assert gpu.ollama_env(GPU("amd", "c", 1), environ={"ATUN_OLLAMA_VULKAN": "0"}) == {}
    assert gpu.ollama_env(RTX, environ={"ATUN_OLLAMA_VULKAN": "1"})["OLLAMA_VULKAN"] == "1"


def test_start_server_passes_the_right_environment(monkeypatch):
    seen = {}

    class P:
        def __init__(self, cmd, env=None, **kw):
            seen["env"] = env
    monkeypatch.setattr(ollama.subprocess, "Popen", P)
    monkeypatch.setattr(ollama.shutil, "which", lambda n: "/usr/bin/ollama")
    monkeypatch.setattr(ollama, "server_up", lambda url: True)
    for g, vulkan in ((RTX, None), (GPU("amd", "card1", 4096), "1")):
        force(monkeypatch, g)
        monkeypatch.delenv("OLLAMA_VULKAN", raising=False)
        assert ollama.start_server("http://localhost:11434", lambda m: None)
        assert seen["env"].get("OLLAMA_VULKAN") == vulkan
        assert (seen["env"].get("OLLAMA_FLASH_ATTENTION") == "1") == (g.vendor == "nvidia")
    assert "ollama serve" in ollama.manual_start_hint()


def test_settings_on_nvidia_default_to_the_30b_coder_and_a_32k_window(monkeypatch):
    force(monkeypatch, RTX)
    s = get_settings()
    assert s.model == "qwen3-coder:30b" and s.num_ctx == 65536 and s.context_tokens == int((65536 - 4096) * 0.85)
    monkeypatch.setenv("ATUN_NUM_CTX", "20000")
    monkeypatch.setenv("ATUN_MODEL", "qwen3:14b")
    s = get_settings()
    assert s.model == "qwen3:14b" and s.num_ctx == 20000 and _context_budget() == int((20000 - 4096) * 0.85)


def test_a_saved_model_beats_the_gpu_recommendation(monkeypatch):
    from atun.config import save_state_values
    force(monkeypatch, RTX)
    save_state_values(model="my-own-model")
    assert get_settings().model == "my-own-model"


def test_amd_and_no_gpu_keep_todays_defaults(monkeypatch):
    for g in (GPU("amd", "card1", 4096), GPU("none")):
        force(monkeypatch, g)
        s = get_settings()
        assert s.model == "hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M" and s.num_ctx == 16384 and s.context_tokens == int((16384 - 4096) * 0.85)


def test_doctor_reports_the_nvidia_card_and_the_recommendation(monkeypatch):
    from atun.cli import doctor
    force(monkeypatch, RTX)
    rows = {r.name: r for r in doctor.check_gpu()}
    assert rows["nvidia"].ok and "RTX PRO 4500" in rows["nvidia"].detail
    assert "qwen3-coder:30b" in rows["recommended"].detail and "65,536" in rows["recommended"].detail
    assert "OLLAMA_FLASH_ATTENTION=1" in rows["ollama env"].detail and "systemctl edit ollama" in rows["ollama env"].detail
    force(monkeypatch, GPU("nvidia", "x", 32000, 31000))
    assert not doctor.check_gpu()[0].ok                                         # almost no VRAM free: flagged


def test_setup_model_pulls_on_request(monkeypatch):
    from atun.cli import setup_model as sm
    force(monkeypatch, RTX)
    pulled = []
    state = {"have": False}
    monkeypatch.setattr(sm.ol, "server_up", lambda url: True)
    monkeypatch.setattr(sm.ol, "has_model", lambda url, m: state["have"])
    monkeypatch.setattr(sm.ol, "pull_model", lambda m: pulled.append(m) or state.update(have=True) or True)
    monkeypatch.setattr(sm.ol, "native_renderer_for", lambda m: None)
    assert sm.run_setup_model(None) == 1 and not pulled                          # without --pull it only says how
    assert sm.run_setup_model(None, pull=True) == 0 and pulled == ["qwen3-coder:30b"]


def test_nvidia_gets_a_quantised_kv_cache_that_the_user_can_change_or_turn_off(monkeypatch):
    on = gpu.ollama_env(RTX, environ={})
    assert on["OLLAMA_KV_CACHE_TYPE"] == "q8_0" and on["OLLAMA_FLASH_ATTENTION"] == "1"
    assert gpu.ollama_env(RTX, environ={"ATUN_KV_CACHE": "q4_0"})["OLLAMA_KV_CACHE_TYPE"] == "q4_0"
    assert "OLLAMA_KV_CACHE_TYPE" not in gpu.ollama_env(RTX, environ={"ATUN_KV_CACHE": "f16"})
    assert "OLLAMA_KV_CACHE_TYPE" not in gpu.ollama_env(RTX, environ={"OLLAMA_KV_CACHE_TYPE": "f16"})          # what the user set wins
    assert "OLLAMA_KV_CACHE_TYPE" not in gpu.ollama_env(GPU("amd", "card0", 4096), environ={})                # Vulkan path unchanged


def test_the_context_budget_of_the_atun_server_model_follows_the_servers_window_not_the_100k_of_a_cloud_api(monkeypatch):
    from atun.config import _context_budget
    monkeypatch.setenv("ATUN_PROVIDER", "atun-model")
    monkeypatch.delenv("ATUN_CONTEXT_TOKENS", raising=False)
    monkeypatch.delenv("ATUN_MAX_TOKENS", raising=False)
    monkeypatch.setenv("ATUN_REMOTE_NUM_CTX", "32768")
    assert _context_budget() == int((32768 - 8192) * 0.85) == 20889          # room for a full reply: the server caps one at ATUN_MAX_PREDICT (8192)
    monkeypatch.setenv("ATUN_REMOTE_NUM_CTX", "65536")
    assert _context_budget() == int((65536 - 8192) * 0.85)
    monkeypatch.setenv("ATUN_PROVIDER", "gemini")
    assert _context_budget() == 100000                                         # a cloud API keeps its big budget
    monkeypatch.setenv("ATUN_CONTEXT_TOKENS", "5000")
    assert _context_budget() == 5000                                           # an explicit setting wins
