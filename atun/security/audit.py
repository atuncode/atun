"""Append-only JSONL audit trail of every command, edit and process action (secrets redacted).

Location: $ATUN_STATE_DIR/audit or ~/.local/state/atun/audit. Disable with ATUN_AUDIT=false.
This is a local record for your own review; it is not tamper-proof.
"""
import json
import os
import time
from pathlib import Path

from atun.security.redact import redact


def audit_dir() -> Path:
    base = os.getenv("ATUN_STATE_DIR")
    return (Path(base) if base else Path.home() / ".local" / "state" / "atun") / "audit"


def audit(session_id: str, event: str, **fields) -> None:
    if os.getenv("ATUN_AUDIT", "true").lower() in ("0", "false", "no", "off"):
        return
    try:
        d = audit_dir()
        d.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": session_id, "event": event,
               **{k: redact(v) if isinstance(v, str) else v for k, v in fields.items()}}
        f = d / f"audit-{time.strftime('%Y%m%d')}.jsonl"
        new = not f.exists()
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if new and os.name == "posix":
            f.chmod(0o600)
    except OSError:
        pass  # auditing must never break the agent
