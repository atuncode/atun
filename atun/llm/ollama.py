"""Make sure the local model is actually usable: server up, model present, weights preloaded on the GPU."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

from atun.config import get_settings


def _http(url: str, data: Optional[dict] = None, timeout: float = 5):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


def server_up(url: str) -> bool:
    try:
        _http(f"{url}/api/tags", timeout=2)
        return True
    except Exception:
        return False


def manual_start_hint() -> str:
    from atun import gpu
    env = gpu.ollama_env()
    return " ".join(f"{k}={v}" for k, v in env.items()) + " ollama serve" if env else "ollama serve"


def start_server(url: str, say: Callable[[str], None]) -> bool:
    host = urlparse(url).hostname or ""
    if host not in ("localhost", "127.0.0.1", "::1"):
        return False
    exe = shutil.which("ollama")
    if not exe:
        say("ollama is not installed (https://ollama.com/download)")
        return False
    from atun import gpu
    env = dict(os.environ)
    env.update(gpu.ollama_env(environ=env))                    # Radeon iGPU: Vulkan. NVIDIA: CUDA, flash attention, one parallel slot
    env.setdefault("OLLAMA_KEEP_ALIVE", get_settings().keep_alive)
    log = Path.home() / ".cache" / "atun" / "ollama.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    kw = ({"creationflags": 0x00000008 | 0x00000200} if sys.platform == "win32" else {"start_new_session": True})
    subprocess.Popen([exe, "serve"], env=env, stdout=open(log, "ab"), stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, **kw)
    say(f"starting ollama serve (log: {log})")
    for _ in range(40):
        if server_up(url):
            return True
        time.sleep(0.5)
    return False


def models_dir() -> Path:
    return Path(os.getenv("OLLAMA_MODELS") or Path.home() / ".ollama" / "models")


def installed_offline() -> list:
    """(name, bytes) of the models on disk, read from Ollama's manifests: works while the server is stopped."""
    base = models_dir() / "manifests"
    out = []
    try:
        files = [f for f in base.rglob("*") if f.is_file()]
    except OSError:
        return []
    for f in files:
        parts = f.relative_to(base).parts
        if len(parts) < 4:
            continue
        registry, ns, tag = parts[0], parts[1], parts[-1]
        model = "/".join(parts[2:-1])
        name = (f"{model}:{tag}" if registry == "registry.ollama.ai" and ns == "library"
                else f"{ns}/{model}:{tag}" if registry == "registry.ollama.ai" else f"{registry}/{ns}/{model}:{tag}")
        try:
            size = sum(int(layer.get("size", 0)) for layer in json.loads(f.read_text()).get("layers", []))
        except (OSError, ValueError, AttributeError):
            size = 0
        out.append((name, size))
    return sorted(out)


def list_models(url: str) -> list:
    return sorted(((m["name"], m.get("size", 0)) for m in _http(f"{url}/api/tags").get("models", [])))


def model_info(url: str, model: str) -> dict:
    """/api/show for a model: capabilities, template, details ({} when unavailable)."""
    try:
        return _http(f"{url}/api/show", {"model": model}, timeout=10)
    except Exception:
        return {}


# Models whose chat template, when imported from Hugging Face, does not match the tool-call format they were trained on.
# Ollama ships dedicated renderers/parsers for them; a derived model that sets RENDERER/PARSER makes the model issue real
# tool calls instead of printing them as text. Measured: Qwen3-Coder-30B (UD-Q3_K_XL) gave 0 structured calls with the
# imported template and 1/1 with the renderer. Key = lower-case substring of the model name.
NATIVE_TOOL_RENDERERS = {"qwen3-coder": "qwen3-coder"}


def native_renderer_for(model: str) -> Optional[str]:
    low = model.lower()
    return next((r for key, r in NATIVE_TOOL_RENDERERS.items() if key in low), None)


def has_native_tools(url: str, model: str) -> bool:
    """True when the model is already configured with a dedicated renderer (or needs none)."""
    if native_renderer_for(model) is None:
        return True
    return "RENDERER" in (model_info(url, model).get("modelfile") or "")


def variant_name(model: str) -> str:
    base = re.sub(r"[^a-z0-9._-]+", "-", model.split("/")[-1].lower()).strip("-")
    return ("atun-" + base)[:80]


def _weights_of(modelfile: str) -> str:
    """The `FROM` target of a Modelfile as printed by `ollama show`: the path of the weights blob, not the model name."""
    for line in modelfile.splitlines():
        if line.startswith("FROM "):
            return line[5:].strip()
    return ""


def find_native_variant(url: str, model: str) -> Optional[str]:
    """An installed model built from the same weights as `model` that sets a RENDERER, if any."""
    weights = _weights_of(model_info(url, model).get("modelfile") or "")
    if not weights:
        return None
    try:
        installed = [n for n, _ in list_models(url)]
    except Exception:
        return None
    for name in installed:
        if name == model:
            continue
        mf = model_info(url, name).get("modelfile") or ""
        if _weights_of(mf) == weights and "RENDERER" in mf:
            return name
    return None


def create_native_variant(model: str, say: Callable[[str], None]) -> Optional[str]:
    """`ollama create` a derived model that reuses the same weights (no download). Returns its name."""
    renderer = native_renderer_for(model)
    exe = shutil.which("ollama")
    if not renderer or not exe:
        return None
    name = variant_name(model)
    with tempfile.TemporaryDirectory() as d:
        mf = Path(d) / "Modelfile"
        mf.write_text(f"FROM {model}\nRENDERER {renderer}\nPARSER {renderer}\n")
        say(f"creating {name} (same weights, native tool-call format)...")
        r = subprocess.run([exe, "create", name, "-f", str(mf)], capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        say(f"could not create the variant: {(r.stderr or r.stdout).strip()[-200:]}")
        return None
    return name


def has_model(url: str, model: str) -> bool:
    names = {m["name"] for m in _http(f"{url}/api/tags").get("models", [])}
    return model in names or f"{model}:latest" in names


def pull_model(model: str) -> bool:
    exe = shutil.which("ollama")
    if not exe:
        return False
    return subprocess.call([exe, "pull", model]) == 0


def preload(url: str, model: str) -> None:
    s = get_settings()
    _http(f"{url}/api/generate", {"model": model, "prompt": "", "keep_alive": s.keep_alive, "stream": False,
                                  "options": {"num_ctx": s.num_ctx}}, timeout=600)


def loaded_info(url: str, model: str) -> Optional[dict]:
    for m in _http(f"{url}/api/ps").get("models", []):
        if m["name"] in (model, f"{model}:latest"):
            size, vram = m.get("size", 0) or 1, m.get("size_vram", 0)
            return {"gb": round(size / 1e9, 1), "gpu_pct": round(100 * vram / size), "ctx": m.get("context_length")}
    return None


def loaded_names(url: str) -> list:
    """Names of the models Ollama currently holds in memory."""
    try:
        return [m["name"] for m in _http(f"{url}/api/ps").get("models", [])]
    except Exception:
        return []


def _runner_pids() -> list:
    """PIDs of Ollama's model runner processes (Linux/macOS)."""
    import subprocess
    try:
        out = subprocess.run(["pgrep", "-f", "ollama runner"], capture_output=True, text=True, timeout=5).stdout
        return [int(x) for x in out.split() if x.strip().isdigit() and int(x) != os.getpid()]
    except Exception:
        return []


def unload(url: str, model: str, wait: float = 6.0) -> bool:
    """Free a model's memory. Asks politely (keep_alive=0); some Ollama builds keep the runner anyway, so when the model is
    still resident after `wait` seconds and it is the only one loaded, its runner process is stopped (the server reloads it
    on demand). True when the model is gone."""
    def gone() -> bool:
        return not any(n in (model, f"{model}:latest") for n in loaded_names(url))
    try:
        _http(f"{url}/api/generate", {"model": model, "prompt": "", "keep_alive": 0, "stream": False}, timeout=30)
    except Exception:
        return False
    end = time.time() + wait
    while time.time() < end and not gone():
        time.sleep(0.5)
    if gone():
        return True
    pids = _runner_pids()
    if len(loaded_names(url)) == 1 and len(pids) == 1:
        import signal
        try:
            os.kill(pids[0], signal.SIGTERM)
        except OSError:
            return False
        end = time.time() + 15
        while time.time() < end and not gone():
            time.sleep(0.5)
    return gone()


def ensure_ready(say: Callable[[str], None], ask_pull: Optional[Callable[[str], bool]] = None) -> bool:
    """Returns True when the configured model is loaded and ready. Only for provider=ollama."""
    s = get_settings()
    if s.provider != "ollama":
        say(f"provider={s.provider}: using the API (no local model to load)")
        return True
    url = s.ollama_url
    if not server_up(url):
        say("Ollama is not running")
        if not start_server(url, say) or not server_up(url):
            say("could not start Ollama; start it manually: " + manual_start_hint())
            return False
    if not has_model(url, s.model):
        say(f"model not installed: {s.model}")
        if not (ask_pull and ask_pull(s.model) and pull_model(s.model)):
            return False
    if not has_native_tools(url, s.model):                # prefer a derived model that issues real tool calls
        variant = find_native_variant(url, s.model) or create_native_variant(s.model, say)       # same weights: nothing is downloaded
        if variant:
            say(f"using {variant}: same weights, but it issues real tool calls instead of printing them as text")
            os.environ["ATUN_MODEL"] = variant
            s = get_settings()
    info = loaded_info(url, s.model)
    if not info:
        say(f"loading {s.model} into memory (first load can take a while)...")
        t = time.time()
        try:
            preload(url, s.model)
        except Exception as e:
            say(f"preload failed: {e}")
            return False
        say(f"loaded in {time.time() - t:.0f}s")
        info = loaded_info(url, s.model)
    if info:
        say(f"model ready: {info['gb']} GB, {info['gpu_pct']}% on GPU, ctx {info['ctx']}")
    return True
