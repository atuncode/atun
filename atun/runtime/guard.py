"""Protection for the user's own work: a safety copy of every file that already had uncommitted changes (taken before the
first modification of a session, whoever makes it: an edit tool or a shell command), and a before/after comparison so the
user is always told which files a turn changed, independent of what the model says.

Works inside a git repository (it needs to know what is "dirty"); elsewhere it does nothing."""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

MAX_FILE, MAX_FILES, MAX_TOTAL = 5_000_000, 300, 60_000_000


def _git(root: Path, *args: str) -> Optional[str]:
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def is_repo(root: Path) -> bool:
    return (_git(root, "rev-parse", "--is-inside-work-tree") or "").strip() == "true"


def state(root: Path) -> Dict[str, Tuple[str, str]]:
    """{path relative to root: (git status code, content hash or '-' when deleted)} for every changed or untracked file."""
    out = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".")
    if not out:
        return {}
    top = (_git(root, "rev-parse", "--show-toplevel") or "").strip()
    prefix = ""
    if top:
        try:
            prefix = str(root.resolve().relative_to(Path(top).resolve()))
        except ValueError:
            prefix = ""
    result: Dict[str, Tuple[str, str]] = {}
    parts = out.split("\0")
    i = 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        code, path = e[:2], e[3:]
        if code[0] in "RC":
            i += 1                                    # the next entry is the rename source
        rel = path[len(prefix) + 1:] if prefix and path.startswith(prefix + "/") else path
        f = root / rel
        try:
            h = hashlib.sha1(f.read_bytes()).hexdigest() if f.is_file() else "-"
        except OSError:
            h = "-"
        result[rel] = (code.strip() or "?", h)
    return result


def diff_states(before: Dict[str, Tuple[str, str]], after: Dict[str, Tuple[str, str]]) -> List[Tuple[str, str]]:
    """[(marker, path)]: '+' new/changed-now-dirty, '~' content changed again, '-' removed, '=' restored to clean."""
    out: List[Tuple[str, str]] = []
    for p, (code, h) in sorted(after.items()):
        if p not in before:
            out.append(("+" if code in ("??", "A") else "~", p))
        elif before[p][1] != h:
            out.append(("-" if h == "-" else "~", p))
    for p in sorted(before):
        if p not in after:
            out.append(("=", p))                      # no longer dirty: reverted or committed
    return out


class Guard:
    def __init__(self, root: Path, store: Path):
        self.root, self.store = Path(root), Path(store)
        self.taken = False
        self.files: List[str] = []

    @property
    def files_dir(self) -> Path:
        return self.store / "files"

    def snapshot(self) -> int:
        """Copy every dirty file once. Returns how many were saved (0 outside git or when already taken)."""
        if self.taken:
            return len(self.files)
        self.taken = True
        if not is_repo(self.root):
            return 0
        total = 0
        for rel, (_code, h) in state(self.root).items():
            f = self.root / rel
            if h == "-" or not f.is_file() or len(self.files) >= MAX_FILES:
                continue
            size = f.stat().st_size
            if size > MAX_FILE or total + size > MAX_TOTAL:
                continue
            dest = self.files_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
            self.files.append(rel)
            total += size
        (self.store).mkdir(parents=True, exist_ok=True)
        (self.store / "manifest.json").write_text(json.dumps({"root": str(self.root), "files": self.files}))
        return len(self.files)

    def saved(self) -> List[str]:
        if not self.files and (self.store / "manifest.json").exists():
            try:
                self.files = json.loads((self.store / "manifest.json").read_text()).get("files", [])
            except (OSError, ValueError):
                pass
        return list(self.files)

    def restore(self, rel: str) -> bool:
        src = self.files_dir / rel
        if rel not in self.saved() or not src.is_file():
            return False
        dest = self.root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        return True
