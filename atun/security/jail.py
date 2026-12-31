"""Filesystem jail: which paths the agent may touch, which shell commands reach outside it, and the bwrap sandbox.

Two enforcement levels (the weaker one is advisory, the stronger one is real):
  paths  Commands are scanned for path arguments; anything outside the allowed directories asks the user first.
         This is a HEURISTIC: a command that builds a path at run time (`cat $(echo /et)c/passwd`) is not caught.
  bwrap  The shell runs inside bubblewrap: the rest of the filesystem is read-only, $HOME is hidden, only the project
         and granted directories are writable. The kernel enforces it. Opt-in because it also hides credentials
         (~/.aws, ~/.config/gcloud) that cloud CLIs need unless you bind them explicitly.
"""
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

# Locations that hold credentials. Never granted by a prompt; only an explicit Read(...)/Edit(...) allow rule opens them.
SENSITIVE = ["~/.ssh", "~/.aws", "~/.gnupg", "~/.config/gcloud", "~/.kube", "~/.docker", "~/.netrc",
             "/etc/shadow", "/etc/gshadow", "/etc/sudoers", "/etc/sudoers.d", "/etc/ssh", "/root"]


def sensitive_paths() -> List[str]:
    """SENSITIVE for THIS user. `/root` keeps other users out of root's home; when atun itself runs as root that home is its own
    (its private temp folder, caches and project files live there), and the credential folders under it are listed one by one anyway."""
    own_home = real("~") == real("/root")
    out = [s for s in SENSITIVE if not (s == "/root" and own_home)]
    try:                                                         # atun's own keys, saved choices and server settings, wherever they are configured to be
        from atun.config import atun_home, config_dir
        out += [str(config_dir()), str(atun_home() / "server"), str(atun_home() / "trust.json")]
    except Exception:
        pass
    return out
# Always readable/executable, never writable: toolchains and system binaries. The interpreter atun itself runs
# under is included wherever it lives (a venv, pyenv/asdf shim, or a CI toolcache like /opt/hostedtoolcache):
# it is already trusted by definition, so running it should never need a jail grant.
EXEC_DIRS = ["/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin", "/usr/lib", "/usr/lib64", "/lib", "/lib64",
             str(Path(sys.executable).resolve().parent)]
ALWAYS_OK = {"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/zero", "/dev/tty"}
JAIL_LEVELS = ("off", "paths", "bwrap")     # weakest first
_GLOB = re.compile(r"[*?\[]")
_REDIR = re.compile(r"^[0-9&]*[<>]+\s*")


def real(p: str | Path) -> Path:
    """Absolute path with symlinks resolved (so a link inside the project cannot smuggle you outside)."""
    return Path(os.path.realpath(os.path.expanduser(str(p))))


def is_inside(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


def is_sensitive(path: Path) -> bool:
    return any(is_inside(path, real(s)) for s in sensitive_paths())


class Scope:
    """The set of directories currently reachable: project root, user grants, policy directories and the session's
    PRIVATE temp directory. The shared /tmp is deliberately not included: it holds other programs' files."""

    def __init__(self, root: Path, grants: Optional[Dict[str, Set[str]]] = None, extra: Iterable[str] = (),
                 temp: Optional[Path] = None, everything: bool = False):
        self.everything = everything                   # the user opened every folder ([s]ession / [a]lways at the prompt)
        self.root = real(root)
        self.grants = grants if grants is not None else {}
        self.extra = [real(e) for e in extra]
        self.temp = real(temp) if temp else None

    def dirs(self, mode: Optional[str] = None) -> List[Path]:
        out = [self.root, *self.extra, *([self.temp] if self.temp else [])]
        out += [Path(d) for d, modes in self.grants.items() if mode is None or mode in modes]
        return out

    def allows(self, path: Path, mode: str = "read") -> bool:
        if self.everything:
            return True                                # callers still refuse credential locations first
        p = real(path)
        if str(p) in ALWAYS_OK:
            return True
        if mode == "read" and any(is_inside(p, real(d)) for d in EXEC_DIRS):
            return True
        return any(is_inside(p, d) for d in self.dirs(mode))


# ---------------------------------------------------------------- scanning shell commands for paths
def _candidate(tok: str) -> Optional[str]:
    tok = _REDIR.sub("", tok.strip()).rstrip(";|&)")          # `2>/dev/null;` is /dev/null followed by a separator, not a path called "null;"
    if not tok:
        return None
    if tok.startswith("-"):
        if "=" not in tok:
            return None
        tok = tok.split("=", 1)[1]
    tok = os.path.expandvars(tok)
    if not (tok.startswith(("/", "~", "./", "../")) or tok == ".." or "/../" in tok):
        return None
    return _GLOB.split(tok, 1)[0] or None


_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1")


def strip_inert_text(command: str) -> str:
    """The command without heredoc bodies (text being written to a file) and whole-line comments: neither names a path the
    shell will touch, and text such as 'SSH/IDE' or '(Ollama/Cloud)' inside them looked like paths ('outside the jail: /')."""
    out, ender = [], None
    for line in command.split("\n"):
        if ender is not None:
            if line.strip() == ender:
                ender = None
            continue
        if line.lstrip().startswith("#"):
            continue
        m = _HEREDOC.search(line)
        if m:
            ender = m.group(2)
        out.append(line)
    return "\n".join(out)


def path_tokens(command: str, cwd: Path) -> List[Path]:
    """Absolute, symlink-resolved paths that `command` appears to read or write. `/api/v1`-style strings that do not
    exist on disk are ignored (they are URL paths and the like), as are system binaries."""
    command = strip_inert_text(command)
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    out: List[Path] = []
    for i, tok in enumerate(tokens):
        if tok == "cd" and (i + 1 == len(tokens) or tokens[i + 1] in (";", "&&", "||", "|")):
            out.append(real("~"))                                    # bare `cd` goes home
        c = _candidate(tok)
        if c is None:
            bare = _REDIR.sub("", tok.strip())
            # a plain relative name ("link/key.txt") can still traverse a symlink out of the project: resolve it
            # when it really exists, so only files count (ordinary arguments such as "foo" are not paths)
            if bare and not bare.startswith("-") and "/" in bare and os.path.lexists(Path(cwd) / bare):
                out.append(real(Path(cwd) / bare))
            continue
        p = Path(os.path.expanduser(c))
        p = p if p.is_absolute() else Path(cwd) / p
        p = Path(os.path.normpath(p))
        if c.startswith("/") and not p.exists() and not p.parent.exists():
            continue                                                 # not a filesystem path on this machine
        out.append(real(p))
    return out


def outside_paths(command: str, cwd: Path, scope: Scope) -> List[Path]:
    """Paths the command touches that the scope does not allow (reads are judged by the weaker 'read' rule)."""
    bad = []
    for p in path_tokens(command, cwd):
        if not scope.allows(p, "read") and p not in bad:
            bad.append(p)
    return bad


BROAD = {"/", "/home", "/root", "/etc", "/usr", "/var", "/opt", "/mnt", "/media", "/srv", "/lib", "/lib64", "/bin", "/sbin",
         "/boot", "/sys", "/proc", "/dev", "/run"}


def is_broad(directory: Path) -> bool:
    """Too broad to grant as a whole: a system root, a home directory, or anything that contains a credentials folder."""
    d = real(directory)
    return str(d) in BROAD or d == real("~") or any(is_inside(real(s), d) for s in sensitive_paths())


def grant_target(path: Path) -> Path:
    """What a 'session' grant for `path` should cover: its directory, unless that is too broad; then only the path itself."""
    p = real(path)
    d = p if p.is_dir() else p.parent
    return p if is_broad(d) else d


def grant_dir_for(path: Path) -> Path:
    """The directory to grant for a path: the path itself if it is a directory, else its parent."""
    return path if path.is_dir() else path.parent


# ---------------------------------------------------------------- bubblewrap
def bwrap_available() -> bool:
    return shutil.which("bwrap") is not None


def bwrap_prefix(root: Path, scope: Scope, network: bool = True, binds: Iterable[str] = (), cwd: Optional[Path] = None,
                 cache_dir: Optional[Path] = None) -> List[str]:
    """argv prefix that runs the following command inside the sandbox.
    Whole filesystem read-only; $HOME replaced by an empty tmpfs; project + granted dirs + a persistent cache writable."""
    home = real("~")
    argv = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--tmpfs", str(home)]
    if not network:
        argv.append("--unshare-net")
    if cache_dir:
        cache_dir.mkdir(parents=True, exist_ok=True)
        argv += ["--bind", str(cache_dir), str(home / ".cache")]
    rw = {real(root), *[Path(d) for d, m in scope.grants.items() if "write" in m], *scope.extra}
    ro = {Path(d) for d, m in scope.grants.items() if "write" not in m and "read" in m}
    for d in sorted(rw):
        argv += ["--bind", str(d), str(d)]
    if scope.temp is not None and scope.temp.exists():       # the session's private scratch (run_code writes scripts here)
        argv += ["--bind", str(scope.temp), str(scope.temp)]
    for d in sorted(ro):
        argv += ["--ro-bind", str(d), str(d)]
    for spec in binds:                       # explicit extra mounts, e.g. "~/.aws" or "~/.config/gcloud:rw"
        path, _, mode = spec.partition(":")
        p = real(path)
        if p.exists():
            argv += ["--bind" if mode == "rw" else "--ro-bind", str(p), str(p)]
    argv += ["--setenv", "HOME", str(home), "--chdir", str(cwd or root)]
    return argv


def wrap_command(prefix: List[str], command: str) -> str:
    """One shell string that runs `command` under the sandbox prefix (for Popen(shell=True) callers)."""
    return shlex.join([*prefix, "bash", "-c", command])
