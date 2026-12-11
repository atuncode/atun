"""Dependencies the agent needs to do its job, and how to install them when they are missing.

Three kinds:
  * Python libraries   -> pip, into atun's OWN environment (sys.executable), never the system Python;
  * Chromium           -> `playwright install chromium` (plus its system libraries when root on Debian/Ubuntu);
  * system tools       -> apt / dnf / apk / brew / pacman (pandoc, git, poppler-utils, ...): needs root or passwordless sudo, else the exact
                          command is printed for the user.
`ensure(sess, key)` is what a tool calls when it hits something missing: it asks the user first unless the mode (auto) or ATUN_AUTO_INSTALL
says otherwise. `atun setup` installs everything at once. A script that fails with `ModuleNotFoundError` gets the library installed and is
re-run (see `module_from_error`); only well-known libraries install without asking, because a package name made up by a model could be a
squatted malicious one."""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

Say = Callable[[str], None]

# import name -> pip package, when they differ
MODULE_TO_PKG = {"docx": "python-docx", "PIL": "pillow", "cv2": "opencv-python-headless", "yaml": "pyyaml", "bs4": "beautifulsoup4",
                 "sklearn": "scikit-learn", "fitz": "pymupdf", "pptx": "python-pptx", "dotenv": "python-dotenv", "skimage": "scikit-image",
                 "dateutil": "python-dateutil", "magic": "python-magic", "serial": "pyserial"}
# libraries a script may ask for and that install without a prompt in auto mode (well known, so a typo-squatted name cannot slip in)
AUTO_MODULES = {"docx", "PIL", "matplotlib", "numpy", "pandas", "scipy", "reportlab", "fitz", "openpyxl", "pptx", "markdown", "yaml", "requests",
                "bs4", "lxml", "jinja2", "pypdf", "xlsxwriter", "tabulate", "seaborn", "plotly", "sklearn", "cairosvg", "playwright", "tqdm",
                "rich", "click", "httpx", "pydantic", "dateutil", "pytz", "networkx", "sympy", "pytest", "dotenv", "markdown2", "pygments",
                "svglib", "pdfplumber", "xlrd", "statsmodels", "pillow"}

_TRIED: set = set()                                # (key) already attempted in this process: a failed install is not retried in a loop


# ------------------------------------------------------------------ requirements registry
@dataclass(frozen=True)
class Need:
    key: str
    what: str                                      # what it is needed for
    essential: bool
    check: Callable[[], bool]
    kind: str                                      # python | chromium | system
    pkgs: Dict[str, str] = field(default_factory=dict)      # system: package manager -> package name(s)
    pip: str = ""                                  # python: pip requirement


def have_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def chromium_ok() -> bool:
    if not have_module("playwright"):
        return False
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return os.path.exists(pw.chromium.executable_path)
    except Exception:
        return False


def _py(key: str, mod: str, pip: str, what: str, essential: bool = True) -> Need:
    return Need(key, what, essential, lambda: have_module(mod), "python", pip=pip)


def _sys(tool: str, what: str, essential: bool, **pkgs: str) -> Need:
    return Need(tool, what, essential, lambda: shutil.which(tool) is not None, "system", pkgs=pkgs)


def tesseract_langs() -> Optional[List[str]]:
    """The OCR languages tesseract has (None: not installed or does not run). 'osd' is orientation data, not a language."""
    exe = shutil.which("tesseract")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, timeout=15)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    return [x.strip() for x in r.stdout.splitlines()[1:] if x.strip() and x.strip() != "osd"]


def tesseract_ok() -> bool:
    """tesseract AND the English data: installed without language data it starts and then reads nothing."""
    return "eng" in (tesseract_langs() or [])


def _tool(key: str, what: str, pip: str = "", **pkgs: str) -> Need:
    """An optional code-quality tool: found on PATH or as a Python module; installed with pip when it is a Python package, else by the system package manager."""
    has = lambda: shutil.which(key) is not None or have_module(key)         # noqa: E731
    return Need(key, what, False, has, "python" if pip else "system", pkgs=pkgs, pip=pip)


def needs() -> List[Need]:
    return [
        _py("markdown", "markdown", "markdown>=3.5", "designed documents (HTML/PDF/DOCX)"),
        _py("python-docx", "docx", "python-docx>=1.1", "designed Word documents"),
        _py("cairosvg", "cairosvg", "cairosvg>=2.7", "charts and icons as pictures inside Word documents"),
        _py("pypdf", "pypdf", "pypdf>=4.0", "reading and joining PDFs"),
        _py("openpyxl", "openpyxl", "openpyxl>=3.1", "spreadsheets"),
        _py("python-pptx", "pptx", "python-pptx>=1.0", "PowerPoint files"),
        _py("playwright", "playwright", "playwright>=1.45", "the browser tools and PDF design"),
        Need("chromium", "PDF design and the browser tools (headless or a visible window)", True, chromium_ok, "chromium"),
        _sys("git", "version control (the git tool)", True, apt="git", dnf="git", apk="git", brew="git", pacman="git"),
        _sys("pandoc", "odt/epub/rtf/pptx documents and the fallback for others", True, apt="pandoc", dnf="pandoc", apk="pandoc", brew="pandoc", pacman="pandoc"),
        _sys("pdftotext", "reading PDFs with layout (poppler)", False, apt="poppler-utils", dnf="poppler-utils", apk="poppler-utils", brew="poppler", pacman="poppler"),
        _sys("dot", "architecture and flow diagrams (graphviz)", False, apt="graphviz", dnf="graphviz", apk="graphviz", brew="graphviz", pacman="graphviz"),
        _sys("soffice", "PDF from Word documents when Chromium is not available (LibreOffice)", False, apt="libreoffice-writer", dnf="libreoffice-writer", pacman="libreoffice-fresh"),
        _sys("bwrap", "the kernel sandbox (--jail bwrap)", False, apt="bubblewrap", dnf="bubblewrap", apk="bubblewrap", pacman="bubblewrap"),
        _sys("magick", "image conversion (ImageMagick)", False, apt="imagemagick", dnf="ImageMagick", apk="imagemagick", brew="imagemagick", pacman="imagemagick"),
        Need("tesseract", "OCR for image_read (tesseract with the English language data)", False, tesseract_ok, "system",
             pkgs={"apt": "tesseract-ocr", "dnf": "tesseract tesseract-langpack-eng", "apk": "tesseract-ocr tesseract-ocr-data-eng", "brew": "tesseract", "pacman": "tesseract tesseract-data-eng"}),
        _sys("qpdf", "PDF split/merge/repair", False, apt="qpdf", dnf="qpdf", apk="qpdf", brew="qpdf", pacman="qpdf"),
        _tool("ruff", "Python lint with the modernizing rules, and `atun modernize`", pip="ruff>=0.5"),
        _tool("mypy", "Python type checking after edits", pip="mypy>=1.8"),
        _sys("shellcheck", "shell script checking", False, apt="shellcheck", dnf="ShellCheck", apk="shellcheck", brew="shellcheck", pacman="shellcheck"),
        _sys("cppcheck", "C/C++ bug finding after edits", False, apt="cppcheck", dnf="cppcheck", apk="cppcheck", brew="cppcheck", pacman="cppcheck"),
        _sys("clang-tidy", "C/C++ bugprone/modernize checks (end of turn)", False, apt="clang-tidy", dnf="clang-tools-extra", apk="clang-extra-tools", brew="llvm", pacman="clang"),
        _sys("perlcritic", "Perl best-practice checks", False, apt="libperl-critic-perl", dnf="perl-Perl-Critic", pacman="perl-perl-critic"),
        _sys("rsvg-convert", "SVG to PNG/PDF", False, apt="librsvg2-bin", dnf="librsvg2-tools", apk="rsvg-convert", brew="librsvg", pacman="librsvg"),
    ]


def need(key: str) -> Optional[Need]:
    return next((n for n in needs() if n.key == key), None)


def missing(include_optional: bool = False) -> List[Need]:
    return [n for n in needs() if (n.essential or include_optional) and not n.check()]


# ------------------------------------------------------------------ running installers
_LOG: List[str] = []                               # every line of output of the installers of the current request (shown on demand)
_TAIL: Optional[Callable[[str], None]] = None      # where each line goes while it runs (the status line, or the terminal for `atun setup`)
MAX_LOG = 4000


def _run(cmd: List[str], say: Say, timeout: int = 900, env: Optional[dict] = None) -> Tuple[bool, str]:
    """Run an installer, passing its output on line by line as it arrives (an apt install of TeX takes minutes: the user must see it work)."""
    import select
    say("$ " + " ".join(cmd))
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL,
                             start_new_session=True)
    except OSError as e:
        return False, str(e)
    assert p.stdout is not None
    fd, buf, lines, end = p.stdout.fileno(), b"", [], time.time() + timeout

    def emit(raw: bytes) -> None:
        text = raw.decode("utf-8", "replace").rstrip("\r").rstrip()
        if not text:
            return
        lines.append(text)
        if len(_LOG) < MAX_LOG:
            _LOG.append(text)
        if _TAIL is not None:
            try:
                _TAIL(text)
            except Exception:
                pass
    try:
        while True:
            if time.time() > end:
                _kill(p)
                return False, f"timed out after {timeout}s"
            ready, _, _ = select.select([fd], [], [], 0.5)
            if ready:
                chunk = os.read(fd, 8192)
                if not chunk:
                    break
                buf += chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    emit(raw)
            elif p.poll() is not None:
                break
    except KeyboardInterrupt:                        # the user gave up: the installer must not keep running (a half-done apt leaves dpkg locked)
        _kill(p)
        raise
    if buf:
        emit(buf)
    p.wait()
    return p.returncode == 0, "\n".join(lines[-6:])


def _kill(p: "subprocess.Popen") -> None:
    import signal
    try:
        os.killpg(p.pid, signal.SIGTERM)             # TERM first: apt/dpkg clean up their lock on it
        p.wait(timeout=5)
    except Exception:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            pass


def pkg_manager() -> Optional[str]:
    for tool, name in (("apt-get", "apt"), ("dnf", "dnf"), ("apk", "apk"), ("pacman", "pacman"), ("brew", "brew")):
        if shutil.which(tool):
            return name
    return None


def _privilege() -> Optional[List[str]]:
    """[] when already root, ['sudo','-n'] when passwordless sudo works, None when neither (the command is then only printed)."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    if shutil.which("sudo") and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0:
        return ["sudo", "-n"]
    return None


def system_command(pkgs: List[str]) -> Optional[List[str]]:
    pm = pkg_manager()
    if not pm or not pkgs:
        return None
    base = {"apt": ["apt-get", "install", "-y", "--no-install-recommends"], "dnf": ["dnf", "install", "-y"], "apk": ["apk", "add"],
            "pacman": ["pacman", "-S", "--noconfirm"], "brew": ["brew", "install"]}[pm]
    return base + pkgs


def install_python(pip_req: str, say: Say) -> bool:
    if not have_module("pip"):
        ok, _ = _run([sys.executable, "-m", "ensurepip", "--upgrade"], say, 300)
        if not ok:
            say("this Python has no pip (Debian/Ubuntu: apt install python3-venv python3-pip, then re-run ./install.sh)")
            return False
    ok, tail = _run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q", pip_req], say, 900)
    if not ok:
        say(f"pip install {pip_req} failed: {tail}")
    importlib.invalidate_caches()
    return ok


def install_chromium(say: Say) -> bool:
    if not have_module("playwright") and not install_python("playwright>=1.45", say):
        return False
    cmd = [sys.executable, "-m", "playwright", "install", "chromium"]
    if sys.platform.startswith("linux") and shutil.which("apt-get") and _privilege() == []:
        cmd.insert(4, "--with-deps")                              # the system libraries Chromium needs on a bare Debian/Ubuntu server
    ok, tail = _run(cmd, say, 1800)
    if not ok:
        say(f"playwright install failed: {tail}")
    return ok and chromium_ok()


def install_system(n: Need, say: Say) -> bool:
    pm = pkg_manager()
    pkg = n.pkgs.get(pm or "")
    if not pm or not pkg:
        say(f"no known package for {n.key} on this system ({pm or 'no package manager found'}): install it by hand")
        return False
    cmd = system_command(pkg.split())
    priv = _privilege() if pm != "brew" else []
    if cmd is None or priv is None:
        say("this needs root: run as root or install by hand:  " + " ".join(cmd or [pm, pkg]))
        return False
    env = {"DEBIAN_FRONTEND": "noninteractive"}
    if pm == "apt" and ("apt-update" not in _TRIED):
        _TRIED.add("apt-update")
        _run(priv + ["apt-get", "update", "-qq"], say, 600, env)
    ok, tail = _run(priv + cmd, say, 1800, env)
    if not ok:
        say(f"{' '.join(cmd)} failed: {tail}")
    return ok and shutil.which(n.key) is not None


def install(n: Need, say: Say) -> bool:
    """Install one requirement (no questions: the caller already has the user's consent). Returns True when it is there afterwards."""
    if n.kind == "python":
        ok = install_python(n.pip, say)
    elif n.kind == "chromium":
        ok = install_chromium(say)
    else:
        ok = install_system(n, say)
    return ok and n.check()


def manual_hint(n: Need) -> str:
    if n.kind == "python":
        return f"{sys.executable} -m pip install '{n.pip}'"
    if n.kind == "chromium":
        return f"{sys.executable} -m playwright install chromium   (or: atun setup)"
    cmd = system_command(n.pkgs.get(pkg_manager() or "", "").split())
    return " ".join(cmd) if cmd else f"install {n.key} with your package manager"


# ------------------------------------------------------------------ on demand, from a tool
def _allowed_without_asking(sess, auto_ok_kind: bool) -> Optional[bool]:
    """True: install now. False: never. None: ask the user."""
    env = os.getenv("ATUN_AUTO_INSTALL", "").lower()
    if env in ("0", "false", "no", "off", "never"):
        return False
    if getattr(sess, "plan_only", False):
        return False
    if env in ("1", "true", "yes", "on", "always"):
        return True
    if auto_ok_kind and getattr(sess, "mode", "") == "auto":
        return True
    return None


def _consent(sess, what: str, command: str, auto_ok_kind: bool) -> bool:
    verdict = _allowed_without_asking(sess, auto_ok_kind)
    if verdict is not None:
        return verdict
    confirm = getattr(sess, "confirm", None)
    return bool(confirm(command, f"{what} is missing; install it?")) if confirm else False


def ensure(sess, key: str, say: Optional[Say] = None) -> bool:
    """A tool hit a missing requirement: install it (asking first unless auto mode / ATUN_AUTO_INSTALL allow it). True when it is available."""
    n = need(key)
    if n is None:
        return False
    if n.check():
        return True
    if key in _TRIED:
        return False
    say = say or (lambda m: sess.on_event(f"[setup] {m}") if getattr(sess, "on_event", None) else None)
    if not _consent(sess, n.what, manual_hint(n), auto_ok_kind=n.kind in ("python", "chromium")):
        return False
    _TRIED.add(key)
    sess.log("deps.install", key=key, kind=n.kind)
    return _visible(sess, f"install {key}", lambda: install(n, say))


def _visible(sess, title: str, work: Callable[[], bool]) -> bool:
    """Run an installation so the user SEES it: the latest output line next to the spinner while it runs, and the whole log kept on the step,
    expandable afterwards (Ctrl+O, /out N, /export html)."""
    global _TAIL
    _LOG.clear()
    started, old = time.time(), _TAIL
    _TAIL = lambda line: sess.progress({"type": "tool_output", "line": line})        # noqa: E731
    ok = False
    try:
        ok = work()
        return ok
    finally:
        _TAIL = old
        sess.progress({"type": "tool_log", "title": f"{title} ({'ok' if ok else 'FAILED'}, {time.time() - started:.0f}s)", "text": "\n".join(_LOG), "ok": ok})


_MODULE_ERR = re.compile(r"(?:ModuleNotFoundError|ImportError): No module named '([A-Za-z0-9_.\-]+)'")


def module_from_error(output: str) -> Optional[str]:
    """The top-level module a failed Python script could not import, if that is what failed."""
    m = _MODULE_ERR.search(output or "")
    return m.group(1).split(".")[0] if m else None


def ensure_module(sess, module: str, say: Optional[Say] = None) -> bool:
    """A script needs `module`: install its pip package into atun's environment and report whether it is importable now."""
    if have_module(module):
        return True
    pkg = MODULE_TO_PKG.get(module, module)
    key = f"pip:{pkg}"
    if key in _TRIED or not re.fullmatch(r"[A-Za-z0-9_.\-]+", pkg):
        return False
    say = say or (lambda m: sess.on_event(f"[setup] {m}") if getattr(sess, "on_event", None) else None)
    if not _consent(sess, f"the Python library '{pkg}'", f"{sys.executable} -m pip install {pkg}", auto_ok_kind=module in AUTO_MODULES):
        return False
    _TRIED.add(key)
    sess.log("deps.install", key=key, kind="python")
    return _visible(sess, f"pip install {pkg}", lambda: install_python(pkg, say) and have_module(module))


def reset_tried() -> None:
    _TRIED.clear()
