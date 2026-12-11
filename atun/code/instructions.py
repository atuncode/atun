"""Project instruction files, loaded like Claude Code loads CLAUDE.md (modes mirror its `instructionFiles` option):
  claude-md                  ATUN.md / CLAUDE.md only
  claude-md-or-agents-md     (default) per directory: ATUN.md/CLAUDE.md if present, else AGENTS.md
  claude-md-and-agents-md    both
  managed-only               only the administrator's file; project and user files are dropped
Order: managed, user, then ancestors down to the project root. Nested directory files are attached the first time
the agent reads something under that directory.
"""
from pathlib import Path
from typing import Optional, Set

from atun.config import config_dir, managed_dir

PRIMARY = ("ATUN.md", ".atun/ATUN.md", "CLAUDE.md", ".claude/CLAUDE.md", "ATUN.local.md", "CLAUDE.local.md")
AGENTS = ("AGENTS.md", ".atun/AGENTS.md")
MAX_FILE, MAX_TOTAL = 6000, 9000


def _text(p: Path) -> str:
    try:
        return p.read_text(errors="replace")[:MAX_FILE]
    except OSError:
        return ""


def dir_files(d: Path, mode: str) -> list:
    primary = [d / n for n in PRIMARY if (d / n).is_file()]
    agents = [d / n for n in AGENTS if (d / n).is_file()]
    if mode == "claude-md":
        return primary
    if mode == "claude-md-and-agents-md":
        return primary + agents
    if mode == "claude-md-or-agents-md":
        return primary or agents
    return []


def load_instructions(root: Path, mode: str = "claude-md-or-agents-md", attached: Optional[Set[str]] = None,
                      budget: int = MAX_TOTAL) -> str:
    parts = []
    managed = managed_dir() / "ATUN.md"
    if managed.is_file():
        parts.append(("managed", managed))
    if mode != "managed-only":
        user = config_dir() / "ATUN.md"
        if user.is_file():
            parts.append(("user", user))
        home = Path.home().resolve()
        chain = []
        for p in list(root.parents)[:4]:
            if p == home or p == Path(p.anchor):
                break
            chain.append(p)
        for d in [*reversed(chain), root]:
            for f in dir_files(d, mode):
                parts.append(("project" if d == root else f"parent {d.name}", f))
    out, used = [], 0
    for label, f in parts:
        t = _text(f).strip()
        if not t:
            continue
        block = f"## {f.name} ({label})\n{t}"
        if used + len(block) > budget:
            break
        out.append(block)
        used += len(block)
        if attached is not None:
            attached.add(str(f))
    return "\n\n".join(out)


def nested_instructions(sess, file: Path) -> str:
    """Instruction files of directories between the project root and `file`, once per session."""
    mode = sess.policy.instruction_files
    if mode == "managed-only" or sess.root not in file.parents:
        return ""
    chain, d = [], file.parent
    while d != sess.root and sess.root in d.parents:
        chain.append(d)
        d = d.parent
    out = []
    for d in reversed(chain):
        for f in dir_files(d, mode):
            if str(f) in sess.attached:
                continue
            sess.attached.add(str(f))
            t = _text(f).strip()
            if t:
                out.append(f"[instructions from {f.relative_to(sess.root)}]\n{t}")
    return "\n".join(out)
