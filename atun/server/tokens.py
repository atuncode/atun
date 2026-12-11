"""API tokens for the network server: random, shown once, stored only as SHA-256 hashes (owner-only file), scoped, optionally expiring.

Scopes: `read` = ask the agent about a project (plan mode, nothing is changed); `exec` = let it edit files and run code (also needs
ATUN_REMOTE_EXEC=1 on the server); `model` = use the server's model from another atun (chat/generate only, never pull or delete). A leaked tokens file cannot be replayed: it holds hashes of 256-bit random values."""
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from atun.config import config_dir

SCOPES = ("read", "exec", "model")
PREFIX = "atun_"


def tokens_file() -> Path:
    return config_dir() / "tokens.json"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _load() -> Dict[str, dict]:
    try:
        return json.loads(tokens_file().read_text())
    except (OSError, ValueError):
        return {}


def _save(data: Dict[str, dict]) -> None:
    f = tokens_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(data, indent=2))
    os.replace(tmp, f)


def create(name: str, scopes: List[str], days: Optional[int] = 90) -> str:
    """A new token (returned ONCE; only its hash is kept). Raises ValueError for a bad name/scope or a name already in use."""
    if not name or not all(c.isalnum() or c in "-_." for c in name) or len(name) > 40:
        raise ValueError("name: letters, digits, - _ . only (max 40)")
    bad = [s for s in scopes if s not in SCOPES]
    if not scopes or bad:
        raise ValueError(f"scopes must be from {', '.join(SCOPES)}")
    data = _load()
    if name in data:
        raise ValueError(f"a token named {name!r} exists: revoke it first")
    token = PREFIX + secrets.token_urlsafe(32)
    data[name] = {"sha256": _hash(token), "scopes": sorted(set(scopes)), "created": int(time.time()),
                  "expires": int(time.time() + days * 86400) if days else None}
    _save(data)
    return token


def revoke(name: str) -> bool:
    data = _load()
    if name not in data:
        return False
    del data[name]
    _save(data)
    return True


def listing() -> List[Tuple[str, List[str], Optional[int]]]:
    return [(n, d.get("scopes", []), d.get("expires")) for n, d in sorted(_load().items())]


def verify(token: str) -> Optional[Tuple[str, List[str], Optional[int]]]:
    """(name, scopes, expires) for a valid unexpired token, else None. Every entry is compared (constant time) whatever the outcome."""
    if not token.startswith(PREFIX) or len(token) > 200:
        return None
    h, found = _hash(token), None
    now = time.time()
    for name, d in _load().items():
        if hmac.compare_digest(h, str(d.get("sha256", ""))) and (not d.get("expires") or d["expires"] > now):
            found = (name, list(d.get("scopes", [])), d.get("expires"))
    return found
