"""`atun doctor`: verifies everything the agent depends on and says exactly what to fix.

Pure check functions return `Check` rows; rendering and the exit code are separate so the logic is testable.
A failed *critical* check makes the exit code non-zero (usable in CI / install scripts)."""
import importlib.util
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from atun import __version__
from atun.code.languages import LANGS
from atun.config import config_dir, get_settings, managed_dir, state_dir
from atun.security.policy import load_policy


@dataclass
class Check:
    group: str
    name: str
    ok: bool
    detail: str = ""
    critical: bool = False
    hint: str = ""


DOC_TOOLS = {  # tool -> what it is used for
    "pandoc": "markdown/docx/html/epub conversion", "soffice": "office -> pdf/docx/xlsx conversion",
    "magick": "image conversion and editing", "rsvg-convert": "SVG -> PNG/PDF", "inkscape": "SVG editing/rendering",
    "pdftotext": "read PDFs", "pdftoppm": "PDF pages -> images", "qpdf": "PDF split/merge/repair",
    "tesseract": "OCR", "ffmpeg": "audio/video/image conversion", "gs": "PDF rendering (Ghostscript)", "dot": "Graphviz diagrams",
}
PY_LIBS = {  # import name -> pip package
    "docx": "python-docx", "PIL": "pillow", "matplotlib": "matplotlib", "openpyxl": "openpyxl", "pptx": "python-pptx",
    "fitz": "pymupdf", "pypdf": "pypdf", "reportlab": "reportlab", "cairosvg": "cairosvg", "markdown": "markdown",
}
CLOUD_TOOLS = ["aws", "gcloud", "az", "bq", "gsutil", "kubectl", "terraform"]


def check_runtime(which: Callable = shutil.which) -> List[Check]:
    ok = sys.version_info >= (3, 14)
    return [
        Check("Runtime", "python", ok, f"{sys.version.split()[0]} at {sys.executable}", critical=True,
              hint="atun needs Python 3.14 or newer"),
        Check("Runtime", "atun", True, f"version {__version__}"),
        Check("Runtime", "git", bool(which("git")), which("git") or "not found", hint="install git"),
    ]


TESTED_PYTHON = ((3, 14), (3, 14))


def check_python_window() -> List[Check]:
    """Python outside the range atun is tested on may still work, but say so before a live run finds out."""
    cur = sys.version_info[:2]
    ok = TESTED_PYTHON[0] <= cur <= TESTED_PYTHON[1]
    lo, hi = (".".join(map(str, v)) for v in TESTED_PYTHON)
    return [Check("Runtime", "python version", ok, f"{cur[0]}.{cur[1]} (tested {lo} to {hi})", hint=f"use Python {lo}-{hi}: newer versions are untested")]


def check_skill_tools() -> List[Check]:
    """Build a skill tool exactly as a skill's skill.py would: a Python-version or langchain change that breaks it is found here, not by a user."""
    import tempfile

    from atun.runtime.session import Session
    from atun.skill import Manifest, load_python
    from atun.tools.hooking import make_hooked
    try:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "doctor-check"
            d.mkdir()
            (d / "skill.py").write_text('def register(api):\n    @api.tool()\n    def ping(ctx, word: str) -> str:\n        """Echo."""\n        return word\n')
            sess = Session(root=Path(td), mode="manual")
            try:
                tools = load_python(sess, Manifest("doctor-check", "x", d, "user"), make_hooked(sess))
                out = tools[0].tool.invoke({"word": "ok"})
            finally:
                sess.shutdown()
        return [Check("Runtime", "skill tools", out == "ok", "a skill's Python tool builds and runs", critical=True, hint="skills with skill.py cannot load on this Python / library set")]
    except Exception as e:
        return [Check("Runtime", "skill tools", False, f"{type(e).__name__}: {str(e)[:120]}", critical=True, hint="skills with skill.py cannot load on this Python / library set")]


def check_tls() -> List[Check]:
    """The TLS this Python speaks to the providers and to your atun server: certificates are verified, and whether the post-quantum hybrid key exchange
    (X25519MLKEM768, OpenSSL 3.5+) is offered. It protects today's traffic against being recorded now and decrypted by a future quantum computer."""
    import ssl
    ctx = ssl.create_default_context()
    verified = ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    pq = ssl.OPENSSL_VERSION_INFO >= (3, 5)
    return [Check("Security", "TLS verification", verified, "certificates and host names are checked", critical=True),
            Check("Security", "post-quantum key exchange", pq, f"{ssl.OPENSSL_VERSION.split()[1]}: " + ("X25519MLKEM768 hybrid is offered" if pq else "classical only (X25519/ECDH)"),
                  hint="OpenSSL 3.5 or newer (a newer Python build, or your distribution's Python) offers the hybrid; the server's nginx needs it too (server/nginx.example.conf)")]


def check_provider() -> List[Check]:
    """API providers: key present (never shown), the models in the pool with their limits, and today's usage."""
    from atun.config import get_api_key
    from atun.llm.factory import gemini_models
    from atun.llm.providers import limits_for
    from atun.llm.ratelimit import RateLimiter
    s = get_settings()
    has_key = bool(get_api_key("GEMINI_API_KEY", "GOOGLE_API_KEY"))
    rows = [Check("API models", "gemini key", has_key or s.provider != "gemini",
                  "configured" if has_key else "not configured", critical=s.provider == "gemini" and not has_key,
                  hint="run `atun setup-provider gemini`")]
    for prov, label, envs in (("anthropic", "claude key", ("ANTHROPIC_API_KEY",)), ("openai", "openai key", ("OPENAI_API_KEY",)),
                              ("deepseek", "deepseek key", ("DEEPSEEK_API_KEY",))):
        from atun.llm import chatgpt
        from atun.llm.factory import is_openai_cloud
        account = prov == "openai" and chatgpt.signed_in()
        got = bool(get_api_key(*envs)) or account
        local_server = prov == "openai" and s.provider == "openai" and not is_openai_cloud()
        detail = (f"signed in with ChatGPT ({chatgpt.account_label()})" if account else "configured") if got else "not configured"
        rows.append(Check("API models", label, got or s.provider != prov or local_server, detail,
                          critical=s.provider == prov and not got and not local_server, hint=f"run `atun login {'chatgpt' if prov == 'openai' else 'claude' if prov == 'anthropic' else prov}`"))
    if s.provider in ("anthropic", "openai", "deepseek"):
        rows.append(Check("API models", "model in use", True, f"{s.provider}: {s.model}"))
    if s.provider == "atun-model":                      # the saved Atun model login: is the server reachable and does it still accept the token?
        from atun.llm.factory import LLMConfigError, atun_server
        from atun.llm.setup_provider import probe_atun_server
        try:
            base, token = atun_server()
            offered, why = probe_atun_server(base.removesuffix("/ollama"), token)
        except LLMConfigError as e:
            base, offered, why = "", [], str(e)
        rows.append(Check("API models", "atun model server", bool(offered) and not why,
                          f"{base.removesuffix('/ollama')} offers {', '.join(offered)}" if offered and not why else (why or "offers no model"),
                          critical=True, hint="run `atun setup-provider atun-model --url https://your-server`"))
    if has_key:
        for m in gemini_models():
            lim = limits_for(m)
            if lim:
                u = RateLimiter(m, lim).usage_today()
                rows.append(Check("API models", m, u["left"] > 0,
                                  f"{u['requests']}/{lim.rpd} requests today, {lim.rpm}/min, {lim.tpm:,} tokens/min"))
    return rows


def check_model(model: Optional[str] = None) -> List[Check]:
    from atun.llm import ollama as ol
    s = get_settings()
    model = model or s.model
    if s.provider != "ollama":
        return [Check("Model", "provider", True, f"{s.provider} (API; the local model is the fallback)")]
    rows = [Check("Model", "provider", True, f"ollama @ {s.ollama_url}, model {model}")]
    if not ol.server_up(s.ollama_url):
        return rows + [Check("Model", "ollama server", False, "not reachable", critical=True,
                             hint="run `" + ol.manual_start_hint() + "`")]
    rows.append(Check("Model", "ollama server", True, "reachable"))
    try:
        installed = ol.has_model(s.ollama_url, model)
    except Exception as e:  # network/JSON problems: report, do not crash the doctor
        return rows + [Check("Model", "model installed", False, str(e), critical=True)]
    rows.append(Check("Model", "model installed", installed, model, critical=True, hint=f"ollama pull {model}"))
    if installed:
        info = ol.model_info(s.ollama_url, model)
        tools_ok = "tools" in (info.get("capabilities") or [])
        rows.append(Check("Model", "tool calling", tools_ok, "supported" if tools_ok else "not advertised", critical=True,
                          hint="the agent needs a tool-capable model (qwen3, qwen3-coder, llama3.1...)"))
        if ol.native_renderer_for(model):
            native = ol.has_native_tools(s.ollama_url, model)
            variant = None if native else ol.find_native_variant(s.ollama_url, model)
            rows.append(Check("Model", "native tool calls", native or bool(variant),
                              "dedicated renderer" if native else (f"will use {variant}" if variant else
                              "default template: this model prints tool calls as text (atun recovers, less reliably)"),
                              hint="run `atun setup-model` (creates a derived model, same weights, no download)"))
        loaded = ol.loaded_info(s.ollama_url, model)
        rows.append(Check("Model", "loaded in memory", bool(loaded),
                          f"{loaded['gb']} GB, {loaded['gpu_pct']}% on GPU, ctx {loaded['ctx']}" if loaded
                          else "not loaded (loads on first use)"))
    return rows


def check_gpu() -> List[Check]:
    from atun import gpu
    g = gpu.detect()
    if g.vendor == "nvidia":
        p = gpu.profile(g)
        rows = [Check("GPU", "nvidia", g.vram_mb > 0 and (g.vram_mb - g.used_mb) > 4096, gpu.describe(g),
                      hint="little VRAM free: stop the processes using the GPU (nvidia-smi) or lower ATUN_NUM_CTX")]
        if p:
            rows.append(Check("GPU", "recommended", True, f"{p.model}, context {p.num_ctx:,}: {p.note}"))
        rows.append(Check("GPU", "ollama env", True, "atun starts Ollama with " + (" ".join(f"{k}={v}" for k, v in gpu.ollama_env(g).items()) or "your own settings")
                          + "; if Ollama runs as a systemd service set these with `sudo systemctl edit ollama`"))
        return rows
    rows = []
    for dev in sorted(Path("/sys/class/drm").glob("card*/device")):
        gtt, vram = dev / "mem_info_gtt_total", dev / "mem_info_vram_total"
        if not (gtt.exists() and vram.exists()):
            continue
        def rd(name: str, _dev: Path = dev) -> float:
            return int((_dev / name).read_text()) / 2**20

        vt, vu, gt, gu = rd("mem_info_vram_total"), rd("mem_info_vram_used"), rd("mem_info_gtt_total"), rd("mem_info_gtt_used")
        free_gtt = gt - gu
        rows.append(Check("GPU", dev.parent.name, free_gtt > 1024,
                          f"VRAM {vu:.0f}/{vt:.0f} MiB, shared {gu:.0f}/{gt:.0f} MiB (free shared {free_gtt:.0f} MiB)",
                          hint="little shared memory left: close apps, lower ATUN_NUM_CTX, or raise amdgpu.gttsize"))
    return rows or [Check("GPU", "amdgpu", True, "no AMD GPU memory pools found (CPU or other GPU)")]


def check_languages(which: Callable = shutil.which) -> List[Check]:
    have = [n for n, l in LANGS.items() if which(l.tool) or l.tool == sys.executable]
    missing = [n for n in LANGS if n not in have]
    return [Check("Languages", "installed", True, ", ".join(have)),
            Check("Languages", "missing", not missing, ", ".join(missing) or "-", hint="install the toolchains you need")]


def _ocr_row(which: Callable, langs: Optional[Callable]) -> Check:
    """tesseract on PATH is not enough: without language data it runs and reads nothing, so say that instead of a green tick."""
    why = DOC_TOOLS["tesseract"]
    if not which("tesseract"):
        return Check("Documents & images", "tesseract", False, f"missing ({why})")
    have = langs() if langs else ["eng"]
    if have is None:
        return Check("Documents & images", "tesseract", False, "installed but does not run", hint="reinstall tesseract")
    if "eng" not in have:
        return Check("Documents & images", "tesseract", False, f"installed WITHOUT language data (has: {', '.join(have) or 'none'}): OCR reads nothing",
                     hint="install the English data: tesseract-ocr-eng (Debian/Ubuntu) · tesseract-langpack-eng (Fedora) · tesseract-data-eng (Arch) · anywhere else: download eng.traineddata from github.com/tesseract-ocr/tessdata_fast into /usr/share/tessdata (or any folder, then set TESSDATA_PREFIX)")
    return Check("Documents & images", "tesseract", True, f"{why} ({', '.join(have[:6])})")


def check_vision() -> List[Check]:
    """Can the active model look at images (image_read)? Informational: OCR still works without it."""
    from atun.tools.vision import vision_capable
    s = get_settings()
    on = vision_capable(s.provider, s.model)
    return [Check("Documents & images", "image reading (vision)", True,
                  f"on: {s.model} can look at pictures" if on else f"off for {s.model}: image_read gives OCR text only (ATUN_VISION=1 if it can see)")]


def check_documents(which: Callable = shutil.which, find_spec: Callable = importlib.util.find_spec,
                    langs: Optional[Callable] = None) -> List[Check]:
    if langs is None and which is shutil.which:                       # the real machine (tests pass their own `which`)
        from atun.runtime.deps import tesseract_langs as langs
    rows = [(_ocr_row(which, langs) if t == "tesseract" else
             Check("Documents & images", t, bool(which(t)), why if which(t) else f"missing ({why})"))
            for t, why in DOC_TOOLS.items()]
    libs_ok = [i for i in PY_LIBS if find_spec(i)]
    libs_missing = [PY_LIBS[i] for i in PY_LIBS if i not in libs_ok]
    rows.append(Check("Documents & images", "python libs", not libs_missing,
                      f"have: {', '.join(libs_ok) or '-'}" + (f" | missing: {', '.join(libs_missing)}" if libs_missing else ""),
                      hint=f"{sys.executable} -m pip install {' '.join(libs_missing)}" if libs_missing else ""))
    return rows


def check_designed_documents(find_spec: Callable = importlib.util.find_spec) -> List[Check]:
    miss = [pkg for mod, pkg in (("markdown", "markdown"), ("docx", "python-docx")) if not find_spec(mod)]
    return [Check("Documents & images", "designed documents", not miss, "cover/cards/callouts to HTML, DOCX, PDF" if not miss else f"missing {', '.join(miss)}",
                  hint=f"{sys.executable} -m pip install {' '.join(miss)}" if miss else "")]


def check_browser(find_spec: Callable = importlib.util.find_spec) -> List[Check]:
    """Playwright + Chromium: the browse/browser scraping tools and designed PDFs."""
    if not find_spec("playwright"):
        return [Check("Browser", "playwright", False, "not installed", hint="atun setup   (installs Playwright and Chromium)")]
    from atun.tools.browser import browser_available
    why = browser_available()
    visible = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) or sys.platform != "linux"
    return [Check("Browser", "chromium", why is None, "ready: browse, browser, designed PDF" if why is None else why,
                  hint="atun setup   (installs Chromium)" if why else ""),
            Check("Browser", "window", True, "visible window" if visible else "no display: the browser tool runs headless")]


def check_cloud(which: Callable = shutil.which) -> List[Check]:
    rows = [Check("Cloud", t, bool(which(t)), which(t) or "not installed") for t in CLOUD_TOOLS]
    rows.append(Check("Cloud", "aws config", (Path.home() / ".aws").exists(), str(Path.home() / ".aws")))
    rows.append(Check("Cloud", "gcloud config", (Path.home() / ".config" / "gcloud").exists(),
                      str(Path.home() / ".config" / "gcloud")))
    return rows


def check_policy(root: Path) -> List[Check]:
    pol = load_policy(root)
    rows = [Check("Policy", "layers", True, ", ".join(f"{k}" for k in pol.sources) or "none (built-in defaults)")]
    if pol.problems:
        rows.append(Check("Policy", "unreadable files", False, "; ".join(pol.problems), critical=pol.locked,
                          hint="fix the JSON; an unreadable managed file locks atun into manual mode"))
    if pol.locked:
        rows.append(Check("Policy", "locked", False, "managed settings unreadable: manual mode only", critical=True))
    if pol.pending_trust:
        rows.append(Check("Policy", "untrusted project rules", False,
                          "this project ships allow-rules/hooks that are ignored until you trust them (start atun here)"))
    rows.append(Check("Policy", "max mode", True, pol.max_mode or "none (up to auto)"))
    return rows


def check_jail(root: Path, runner: Callable = subprocess.run, which: Callable = shutil.which) -> List[Check]:
    """Filesystem jail: the configured level, whether the kernel sandbox (bubblewrap) is usable here, and policy floors."""
    from atun.security.jail import bwrap_available
    s = get_settings()
    pol = load_policy(root)
    rows = [Check("Jail", "level", True, f"{s.jail} (policy floor: {pol.jail_min or 'none'}); outside the project: "
                  f"{'never allowed' if not pol.allow_outside_root else 'asks first'}")]
    have = bwrap_available() if which is shutil.which else bool(which("bwrap"))
    usable = False
    if have:
        try:
            usable = runner(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            usable = False
    need = "bwrap" in (s.jail, pol.jail_min)
    rows.append(Check("Jail", "bubblewrap sandbox", usable or not need,
                      "usable (kernel-enforced jail available: --jail bwrap)" if usable else
                      ("installed but unprivileged user namespaces are blocked" if have else "not installed"),
                      critical=need and not usable,
                      hint="install bubblewrap (and allow unprivileged user namespaces) to use --jail bwrap"))
    rows.append(Check("Jail", "path scanning", True, "active: commands naming paths outside the project ask first "
                      "(a heuristic; only the sandbox is enforced by the kernel)"))
    return rows


def check_storage() -> List[Check]:
    rows = []
    for label, p in (("state dir", state_dir()), ("config dir", config_dir())):
        probe = p
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        rows.append(Check("Storage", label, os.access(probe, os.W_OK), str(p)))
    rows.append(Check("Storage", "managed dir", True, f"{managed_dir()} ({'present' if managed_dir().exists() else 'absent'})"))
    free_gb = shutil.disk_usage(Path.home()).free / 1e9
    rows.append(Check("Storage", "free disk (home)", free_gb > 5, f"{free_gb:.0f} GB", hint="models need many GB"))
    return rows


def run_checks(root: Optional[Path] = None, model: bool = True) -> List[Check]:
    root = (root or Path.cwd()).resolve()
    rows = check_runtime() + check_python_window() + check_skill_tools() + check_tls()
    if model:
        rows += check_model() + check_provider() + check_gpu()
    return rows + check_languages() + check_documents() + check_designed_documents() + check_vision() + check_browser() + check_cloud() + check_policy(root) + check_jail(root) + check_storage()


def exit_code(rows: List[Check]) -> int:
    return 1 if any(not r.ok and r.critical for r in rows) else 0


def render(rows: List[Check], color: bool = True) -> str:
    c = (lambda code, s: f"\033[{code}m{s}\033[0m") if color else (lambda code, s: s)
    out, group = [], None
    for r in rows:
        if r.group != group:
            group = r.group
            out.append(f"\n{c('36', group)}")
        mark = c("32", "✔") if r.ok else (c("31", "✘") if r.critical else c("33", "·"))
        out.append(f"  {mark} {r.name:<22} {r.detail}")
        if not r.ok and r.hint:
            out.append(c("2", f"      → {r.hint}"))
    bad = [r for r in rows if not r.ok and r.critical]
    out.append("")
    out.append(c("31", f"{len(bad)} critical problem(s): " + ", ".join(r.name for r in bad)) if bad
               else c("32", "all critical checks passed"))
    return "\n".join(out)
