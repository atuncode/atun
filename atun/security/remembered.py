"""Approvals remembered per project: the commands you answered "always" to and the directories outside the project you allowed "always".

Stored in the USER's config directory (approvals.json, owner-only), keyed by the project's real path, and never read from the project
folder itself: a cloned repository cannot ship approvals for itself (that is what the project trust prompt is for).
Only things that are safe to repeat are remembered: a command that auto mode would also refuse (cloud CLIs, rm -rf, git push, global
installs, in-place edits) stays "this session only", and credential directories are never stored."""
import json
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from atun.config import config_dir
from atun.security.jail import is_sensitive, real
from atun.security.permissions import _META, auto_ok, can_widen, prefix_key, program_of, valid_key

_LOCK = threading.Lock()


def _file() -> Path:
    return config_dir() / "approvals.json"


def _read() -> dict:
    try:
        data = json.loads(_file().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(data: dict) -> None:
    f = _file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(f.parent), prefix=".approvals-")
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, f)                          # atomic: two atun sessions never see a half-written file
    except OSError:
        pass


def _key(root: Path) -> str:
    return str(real(root))


@dataclass
class Remembered:
    commands: List[str] = field(default_factory=list)            # command prefixes ("pytest -q")
    dirs: Dict[str, List[str]] = field(default_factory=dict)     # directory -> ["read", "write"]
    outside: bool = False                                        # every folder outside the project


def load(root: Path) -> Remembered:
    """What was remembered for this project (empty when nothing was)."""
    e = _read().get(_key(root), {})
    cmds = [c for c in e.get("commands", []) if isinstance(c, str) and valid_key(c)]
    dirs = {d: [m for m in modes if m in ("read", "write")] for d, modes in (e.get("dirs") or {}).items() if isinstance(modes, list)}
    return Remembered(cmds, dirs, e.get("outside") is True)


def can_remember_command(command: str) -> bool:
    return bool(prefix_key(command)) and auto_ok(command) and not _META.search(command)


def key_for(command: str, wide: bool = False) -> str:
    """What gets remembered: the narrow prefix, or (wide) the program itself. '' when this command cannot be remembered that way."""
    if wide:
        return program_of(command) if can_widen(command) else ""
    return prefix_key(command) if can_remember_command(command) else ""


def compound_keys(command: str) -> Optional[List[str]]:
    """For a pipeline/list: the keys of its parts that are not read-only (what an 'always' answer would remember), or None when some part cannot be
    remembered (a script, an interpreter, a redirect to a file, substitution...): then the whole command is asked every time."""
    from atun.security.permissions import ALLOW, benign_redirect, classify, split_compound_ex
    ex = split_compound_ex(command)
    if not ex or not all(benign_redirect(f) for f in ex[1]):
        return None
    parts = ex[0]
    keys: List[str] = []
    for part in parts:
        if classify(part)[0] == ALLOW:
            continue
        key = key_for(part)
        if not key:
            return None
        keys.append(key)
    return keys


def auto_session_keys(command: str) -> Optional[List[str]]:
    """AUTO mode, the user said [y]es to a safety question: the keys to remember for the rest of the session so the same kind of work is not asked again
    (`gcloud run deploy` today, `gcloud run deploy` with other flags in a minute). None when this command must ask every time (destructive verbs, secret reads,
    infrastructure applies, git push, rm -rf, system installs...: see permissions.repeat_blocked)."""
    from atun.security.permissions import ALLOW, benign_redirect, classify, repeat_blocked, split_compound_ex
    ex = split_compound_ex(command) if _META.search(command) else ([command], [])
    if not ex or not all(benign_redirect(f) for f in ex[1]):
        return None
    keys: List[str] = []
    for part in ex[0]:
        if classify(part)[0] == ALLOW:
            continue
        if repeat_blocked(part) or not prefix_key(part):
            return None
        keys.append(prefix_key(part))
    return keys or None


def remember_command(root: Path, command: str, wide: bool = False) -> bool:
    """False when the command is not safe to remember (the caller keeps it for this session only)."""
    key = key_for(command, wide)
    if not key:
        return False
    return remember_key(root, key)


def remember_key(root: Path, key: str) -> bool:
    if not valid_key(key):
        return False
    with _LOCK:
        data = _read()
        e = data.setdefault(_key(root), {})
        cmds: List[str] = e.setdefault("commands", [])
        if key not in cmds:
            cmds.append(key)
        _write(data)
    return True


def remember_dir(root: Path, directory: Path, modes: set) -> bool:
    d = real(directory)
    if is_sensitive(d) or not d.is_dir():
        return False
    with _LOCK:
        data = _read()
        e = data.setdefault(_key(root), {}).setdefault("dirs", {})
        e[str(d)] = sorted(set(e.get(str(d), [])) | set(modes))
        _write(data)
    return True


def remember_outside(root: Path) -> None:
    with _LOCK:
        data = _read()
        data.setdefault(_key(root), {})["outside"] = True
        _write(data)


def forget(root: Path, what: str = "all") -> int:
    """Forget one command prefix, one directory, "outside" (every folder), or everything (what='all'). Returns how many entries were removed."""
    with _LOCK:
        data = _read()
        e = data.get(_key(root))
        if not e:
            return 0
        n = 0
        if what == "all":
            n = len(e.get("commands", [])) + len(e.get("dirs", {})) + bool(e.get("outside"))
            data.pop(_key(root), None)
        elif what == "outside":
            n = int(bool(e.pop("outside", False)))
        else:
            if what in e.get("commands", []):
                e["commands"].remove(what)
                n += 1
            try:
                dkey = str(real(Path(what).expanduser()))
            except (OSError, ValueError):
                dkey = what
            for k in (what, dkey):
                if k in e.get("dirs", {}):
                    del e["dirs"][k]
                    n += 1
                    break
        if not e.get("commands") and not e.get("dirs") and not e.get("outside"):
            data.pop(_key(root), None)
        _write(data)
    return n
