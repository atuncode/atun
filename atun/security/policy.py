"""Layered settings and permission rules.

Layers, highest authority first: managed > user > project > local.
    managed : <ATUN_MANAGED_DIR or /etc/atun>/managed-settings.json   (set by an administrator)
    user    : <ATUN_CONFIG_DIR or ~/.config/atun>/settings.json
    project : <root>/.atun/settings.json                              (checked in; may come from a cloned repo)
    local   : <root>/.atun/settings.local.json                        (private)

Format (a subset of Claude Code's settings, so existing hook/permission snippets port over):
    {"permissions": {"allow": ["Bash(npm test:*)"], "ask": ["Bash(git push:*)"], "deny": ["Read(.env)", "Edit(infra/**)"],
                     "maxMode": "auto-edit", "defaultMode": "manual"},
     "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "./check.py"}]}]},
     "instructionFiles": "claude-md-or-agents-md",
     "allowManagedPermissionRulesOnly": false, "allowManagedHooksOnly": false, "disableAllHooks": false}

Invariants (tighten-only):
  * deny beats ask beats allow, whatever layer each came from;
  * a lower layer can add deny/ask but its allow can never override another layer's deny/ask;
  * `maxMode` is a ceiling: the lowest one across layers wins;
  * a managed file that exists but cannot be read FAILS CLOSED (manual mode, no allow rules, no auto approvals);
  * a project's own `allow` rules and hooks are ignored until you trust them (a cloned repo must not be able to
    pre-approve commands or run code on its own).
"""
import fnmatch
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from atun.config import config_dir, managed_dir, state_dir

MODE_ORDER = ("manual", "auto-edit", "auto")
JAIL_ORDER = ("off", "paths", "bwrap")      # weakest first; a layer can only raise the minimum
INSTRUCTION_MODES = ("claude-md", "claude-md-or-agents-md", "claude-md-and-agents-md", "managed-only")

TOOL_KIND = {"run_shell": "Bash", "run_tests": "Bash", "run_code": "Bash", "bg_start": "Bash",
             "edit_file": "Edit", "replace_lines": "Edit", "write_file": "Edit",
             "read_file": "Read", "search": "Read", "glob": "Read", "list_dir": "Read", "repo_map": "Read"}
_KIND_ALIAS = {"write": "Edit", "multiedit": "Edit", "edit": "Edit", "bash": "Bash", "read": "Read", "grep": "Read",
               "glob": "Read", "ls": "Read"}


# ------------------------------------------------------------------ rule matching
_RULE = re.compile(r"^\s*([A-Za-z_]+)\s*(?:\((.*)\))?\s*$", re.S)
_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")


def _canon(kind: str) -> str:
    return _KIND_ALIAS.get(kind.lower(), kind)


def _glob_re(pat: str):
    i, out = 0, ""
    while i < len(pat):
        if pat.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pat.startswith("**", i):
            out += ".*"
            i += 2
        elif pat[i] == "*":
            out += "[^/]*"
            i += 1
        elif pat[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pat[i])
            i += 1
    return re.compile("^" + out + "$")


def _bash_match(spec: str, cmd: str) -> bool:
    spec = spec.strip()
    if spec.endswith(":*"):
        p = spec[:-2].strip()
        return cmd == p or cmd.startswith(p + " ")
    return fnmatch.fnmatchcase(cmd, spec)


def _path_match(spec: str, rel: str, absolute: str) -> bool:
    spec = os.path.expanduser(spec.strip())
    if spec.startswith("./"):
        spec = spec[2:]
    target = absolute if os.path.isabs(spec) else rel
    rx = _glob_re(spec)
    if rx.match(target):
        return True
    if not os.path.isabs(spec) and "/" not in spec:
        if rx.match(os.path.basename(rel)):
            return True
        if not any(c in spec for c in "*?") and spec in rel.split("/"):   # bare directory/file name anywhere
            return True
    return False


def rule_matches(rule: str, kind: str, target: str, absolute: str = "") -> bool:
    m = _RULE.match(rule)
    if not m or _canon(m.group(1)) != kind:
        return False
    spec = m.group(2)
    if spec is None or spec.strip() == "*":
        return True
    return _bash_match(spec, target) if kind == "Bash" else _path_match(spec, target.replace("\\", "/"), absolute)


# ------------------------------------------------------------------ policy
@dataclass
class Policy:
    allow: List[str] = field(default_factory=list)
    ask: List[str] = field(default_factory=list)
    deny: List[str] = field(default_factory=list)
    hooks: Dict[str, list] = field(default_factory=dict)
    instruction_files: str = "claude-md-or-agents-md"
    max_mode: Optional[str] = None
    default_mode: Optional[str] = None
    allowed_providers: Optional[List[str]] = None
    additional_dirs: List[str] = field(default_factory=list)   # directories reachable besides the project
    allow_outside_root: bool = True                           # False (any layer): never leave the project, no prompt
    jail_min: Optional[str] = None                            # strictest jail level demanded by any layer
    locked: bool = False                         # managed settings unreadable -> fail closed
    problems: List[str] = field(default_factory=list)
    sources: Dict[str, str] = field(default_factory=dict)
    pending_trust: Optional[dict] = None         # project allow rules / hooks waiting for the user's approval

    def decide(self, kind: str, target: str, absolute: str = "") -> Optional[str]:
        """'deny' | 'ask' | 'allow' | None. Order is fixed: deny > ask > allow (tighten-only)."""
        segs = [s for s in _SPLIT.split(target) if s] or [target] if kind == "Bash" else [target]
        for r in self.deny:
            if any(rule_matches(r, kind, s, absolute) for s in segs):
                return "deny"
        for r in self.ask:
            if any(rule_matches(r, kind, s, absolute) for s in segs):
                return "ask"
        if not self.locked and self.allow and all(
                any(rule_matches(a, kind, s, absolute) for a in self.allow) for s in segs):
            return "allow"
        return None


def _read_layer(path: Path, name: str, problems: List[str]):
    if not path.exists():
        return None, False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("top level must be a JSON object")
        return data, True
    except Exception as e:
        problems.append(f"{name} settings {path}: {e}")
        return None, True


def _blob_hash(blob: dict) -> str:
    return hashlib.sha256(json.dumps(blob, sort_keys=True).encode()).hexdigest()


def _trust_file() -> Path:
    return state_dir() / "trust.json"


def is_trusted(root: Path, blob: dict) -> bool:
    try:
        return json.loads(_trust_file().read_text()).get(str(root)) == _blob_hash(blob)
    except Exception:
        return False


def trust_project(root: Path, blob: dict) -> None:
    f = _trust_file()
    try:
        data = json.loads(f.read_text()) if f.exists() else {}
    except Exception:
        data = {}
    data[str(root)] = _blob_hash(blob)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, indent=2))


def load_policy(root: Path) -> Policy:
    root = Path(root).resolve()
    paths = {"managed": managed_dir() / "managed-settings.json", "user": config_dir() / "settings.json",
             "project": root / ".atun" / "settings.json", "local": root / ".atun" / "settings.local.json"}
    pol = Policy()
    layers: Dict[str, dict] = {}
    for name, p in paths.items():
        data, existed = _read_layer(p, name, pol.problems)
        if existed:
            pol.sources[name] = str(p)
        if data is not None:
            layers[name] = data
        elif existed and name == "managed":
            pol.locked = True                      # fail closed
    managed = layers.get("managed", {})
    only_perm = bool(managed.get("allowManagedPermissionRulesOnly"))
    only_hooks = bool(managed.get("allowManagedHooksOnly"))
    hooks_off = any(layers.get(n, {}).get("disableAllHooks") for n in ("user", "project", "local"))

    risky_allow: List[str] = []
    risky_hooks: Dict[str, list] = {}
    risky_dirs: List[str] = []
    ceiling = None
    for name in ("managed", "user", "project", "local"):
        d = layers.get(name, {})
        perm = d.get("permissions") or {}
        pol.deny += [r for r in perm.get("deny", []) if isinstance(r, str)]
        pol.ask += [r for r in perm.get("ask", []) if isinstance(r, str)]
        allow = [r for r in perm.get("allow", []) if isinstance(r, str)]
        dirs = [x for x in perm.get("additionalDirectories", []) if isinstance(x, str)]
        if perm.get("allowOutsideRoot") is False:
            pol.allow_outside_root = False
        jl = perm.get("jail")
        if jl in JAIL_ORDER and (pol.jail_min is None or JAIL_ORDER.index(jl) > JAIL_ORDER.index(pol.jail_min)):
            pol.jail_min = jl
        hooks = d.get("hooks") or {}
        if name in ("project", "local"):          # untrusted until approved: only tightening applies
            risky_allow += allow
            risky_dirs += dirs
            for ev, groups in hooks.items():
                risky_hooks.setdefault(ev, []).extend(groups)
        else:
            if name == "managed" or not only_perm:
                pol.allow += allow
                pol.additional_dirs += dirs
            if name == "managed" or not (only_hooks or hooks_off):
                for ev, groups in hooks.items():
                    pol.hooks.setdefault(ev, []).extend(groups)
        m = perm.get("maxMode")
        if m in MODE_ORDER and (ceiling is None or MODE_ORDER.index(m) < MODE_ORDER.index(ceiling)):
            ceiling = m
        if perm.get("defaultMode") in MODE_ORDER:
            pol.default_mode = perm["defaultMode"]
        if d.get("instructionFiles") in INSTRUCTION_MODES and (name == "managed" or "managed" not in layers
                                                               or "instructionFiles" not in managed):
            pol.instruction_files = d["instructionFiles"]
        ap = perm.get("allowedProviders", d.get("allowedProviders"))
        if isinstance(ap, list):                  # intersection: lower layers can only narrow
            ap = [str(x).lower() for x in ap]
            pol.allowed_providers = ap if pol.allowed_providers is None else [x for x in pol.allowed_providers if x in ap]
    pol.max_mode = ceiling
    if pol.default_mode and ceiling and MODE_ORDER.index(pol.default_mode) > MODE_ORDER.index(ceiling):
        pol.default_mode = ceiling

    blob = {"allow": risky_allow, "hooks": risky_hooks, "dirs": risky_dirs}
    if (risky_allow or risky_hooks or risky_dirs) and not only_perm and not only_hooks:
        if is_trusted(root, blob):
            pol.allow += risky_allow
            pol.additional_dirs += risky_dirs
            if not hooks_off:
                for ev, groups in risky_hooks.items():
                    pol.hooks.setdefault(ev, []).extend(groups)
        else:
            pol.pending_trust = blob
    return pol
