"""Which GPU is this, and what does it mean for Ollama: backend environment, default context window, recommended model.

  NVIDIA  -> CUDA (never Vulkan), flash attention, a q8_0 KV cache (`ATUN_KV_CACHE=f16|q8_0|q4_0`), ONE parallel slot (Ollama otherwise multiplies the KV cache by its parallel slots),
             and a context window sized to the VRAM; the default model is Qwen3-Coder-30B-A3B (`qwen3-coder:30b`, Q4_K_M, 19 GB).
  AMD / anything else -> unchanged: Vulkan on, 16K context, the model that was saved or the small default. That is the Radeon iGPU setup.
`ATUN_GPU=nvidia|amd|none` forces the vendor when detection is wrong; ATUN_OLLAMA_VULKAN=0|1 forces the Vulkan switch."""
import functools
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

RECOMMENDED_NVIDIA = "qwen3-coder:30b"        # Ollama library tag, q4_K_M, 19 GB, 256K context window, native tool calls


@dataclass(frozen=True)
class GPU:
    vendor: str = "none"                       # nvidia | amd | none
    name: str = ""
    vram_mb: int = 0                           # total VRAM (all NVIDIA GPUs added: Ollama splits a model across them)
    used_mb: int = 0


@dataclass(frozen=True)
class Profile:
    model: str                                 # what to run when the user has not chosen one
    num_ctx: int
    note: str


def _nvidia() -> Optional[GPU]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "--query-gpu=name,memory.total,memory.used", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=4)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    names: List[str] = []
    total = used = 0
    for line in r.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3 and parts[1].isdigit():
            names.append(parts[0])
            total += int(parts[1])
            used += int(parts[2]) if parts[2].isdigit() else 0
    return GPU("nvidia", " + ".join(names), total, used) if names else None


def _amd() -> Optional[GPU]:
    for dev in sorted(Path("/sys/class/drm").glob("card*/device")):
        f = dev / "mem_info_vram_total"
        if f.exists():
            try:
                return GPU("amd", dev.parent.name, int(f.read_text()) // 2**20)
            except (OSError, ValueError):
                continue
    return None


@functools.lru_cache(maxsize=1)
def detect() -> GPU:
    forced = os.getenv("ATUN_GPU", "").strip().lower()
    if forced in ("none", "amd"):
        return GPU(forced)
    found = _nvidia() if forced in ("", "nvidia") else None
    if found:
        return found
    if forced == "nvidia":
        return GPU("nvidia")
    return _amd() or GPU("none")


def reset() -> None:
    detect.cache_clear()


def profile(gpu: Optional[GPU] = None) -> Optional[Profile]:
    """What to run on this GPU, or None when atun has no opinion (AMD/none keep the saved or default model and the 16K window).
    The context sizes leave room for the model's weights plus the KV cache (about 100 KB per token for Qwen3-Coder-30B-A3B)."""
    g = gpu or detect()
    if g.vendor != "nvidia" or g.vram_mb <= 0:
        return None
    gb = g.vram_mb / 1024
    if gb >= 40:
        return Profile(RECOMMENDED_NVIDIA, 131072, "plenty of room: a 128K window; the q8_0 build (32 GB) also fits")
    if gb >= 28:
        return Profile(RECOMMENDED_NVIDIA, 65536, "19 GB of weights + ~6.4 GB for a 64K window (a 32K window measured 21.8 GB in total); do not use the q8_0 build (32 GB), it would spill to the CPU")
    if gb >= 22:
        return Profile(RECOMMENDED_NVIDIA, 16384, "19 GB of weights leaves room for a 16K window only")
    return Profile("qwen3:14b", 16384, "under 22 GB the 30B model does not fit; qwen3:14b (9 GB) is the good local choice")


def ollama_env(gpu: Optional[GPU] = None, environ: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Environment defaults for `ollama serve` started by atun (anything the user already set wins)."""
    g = gpu or detect()
    env = environ if environ is not None else dict(os.environ)
    out: Dict[str, str] = {}
    vulkan = env.get("ATUN_OLLAMA_VULKAN")
    if g.vendor == "nvidia":
        out["OLLAMA_FLASH_ATTENTION"] = "1"            # faster attention and a smaller KV cache on CUDA
        out["OLLAMA_NUM_PARALLEL"] = "1"               # one agent session: parallel slots would multiply the KV cache for nothing
        out["OLLAMA_MAX_LOADED_MODELS"] = "1"
        kv = env.get("ATUN_KV_CACHE", "q8_0").strip().lower()      # quantised KV cache: ~half the memory per token, near-lossless; needs flash attention
        if kv in ("q8_0", "q4_0"):
            out["OLLAMA_KV_CACHE_TYPE"] = kv
        if vulkan == "1":
            out["OLLAMA_VULKAN"] = "1"
    elif vulkan != "0":
        out["OLLAMA_VULKAN"] = "1"                     # the Radeon iGPU runs through Vulkan
    return {k: v for k, v in out.items() if k not in env}


def default_ctx() -> int:
    p = profile()
    return p.num_ctx if p else 16384


def describe(gpu: Optional[GPU] = None) -> str:
    g = gpu or detect()
    if g.vendor == "nvidia":
        return f"NVIDIA {g.name}, {g.vram_mb / 1024:.0f} GB VRAM ({g.used_mb / 1024:.1f} GB in use)" if g.vram_mb else "NVIDIA GPU"
    if g.vendor == "amd":
        return f"AMD {g.name} (Vulkan)"
    return "no GPU detected (CPU)"
