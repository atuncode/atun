"""Skill folders: the fixed structure people build on, and the public API they import.

A skill is a FOLDER found in ~/.atun/skills/<name>/ (yours), <repo>/skills/<name>/ (shared with the repo) or <repo>/.atun/skills/<name>/
(private to the project):

    <name>/
      SKILL.md        required: frontmatter (name, description, ...) + the instructions the model follows
      skill.py        optional: `def register(api)` adding tools (see Api); runs in atun's process, so it is code you trust
      commands/*.md   optional: slash commands, each a prompt template using $ARGUMENTS
      (anything else: reference files the instructions may point at)

See docs/md/SKILLS.md. Nothing here depends on the model: parsing, validation, and the helpers a skill's Python gets (`ctx`)."""
import functools
import hashlib
import importlib.util
import inspect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from langchain_core.tools import StructuredTool

from atun.code.skillspec import MODES, NAME_RX, PERMISSIONS  # noqa: E402,F401  (re-exported: the folder rules live in code/skillspec.py)

MAX_FILES, MAX_BYTES = 200, 5_000_000


# ------------------------------------------------------------------ manifest
def parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """A small YAML subset: `key: value`, `key: [a, b]`, `key:` followed by `- item` lines, true/false. Returns (fields, body)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}, text
    data: Dict[str, Any] = {}
    key: Optional[str] = None
    for raw in lines[1:end]:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z][\w-]*)\s*:\s*(.*)$", raw)
        if m and not raw.startswith((" ", "\t")):
            key, val = m.group(1).lower(), m.group(2).strip()
            if val == "":
                data[key] = []
            elif val.startswith("[") and val.endswith("]"):
                data[key] = [x.strip().strip("'\"") for x in val[1:-1].split(",") if x.strip()]
            elif val.lower() in ("true", "false"):
                data[key] = val.lower() == "true"
            else:
                data[key] = val.strip("'\"")
        elif key is not None and raw.strip().startswith("- ") and isinstance(data.get(key), list):
            data[key].append(raw.strip()[2:].strip().strip("'\""))
    return data, "\n".join(lines[end + 1:]).lstrip("\n")


@dataclass
class Manifest:
    name: str
    description: str
    dir: Path
    source: str                                   # user | repo | project
    body: str = ""
    mode: str = "instructions"
    mutates: bool = False
    permissions: List[str] = field(default_factory=list)
    requires: List[str] = field(default_factory=list)
    argument_hint: str = ""
    errors: List[str] = field(default_factory=list)

    @property
    def has_code(self) -> bool:
        return (self.dir / "skill.py").is_file()

    @property
    def ok(self) -> bool:
        return not self.errors


def load_manifest(folder: Path, source: str) -> Manifest:
    """Read and validate <folder>/SKILL.md. Problems go to `errors` (the skill is then listed but not loaded), never raise."""
    f = folder / "SKILL.md"
    m = Manifest(folder.name, "", folder, source)
    try:
        data, body = parse_frontmatter(f.read_text(errors="replace"))
    except OSError as e:
        m.errors.append(f"cannot read SKILL.md: {e}")
        return m
    m.body = body
    name = str(data.get("name") or folder.name)
    if not NAME_RX.match(name):
        m.errors.append(f"name {name!r} must be lowercase letters, digits and hyphens (max 40)")
    if name != folder.name:
        m.errors.append(f"name {name!r} must match the folder name {folder.name!r}")
    m.name = name
    m.description = str(data.get("description") or "").strip()
    if not m.description:
        m.errors.append("SKILL.md needs a one-line `description:` (it is what the model sees when choosing a skill)")
    m.mode = str(data.get("mode") or "instructions").lower()
    if m.mode not in MODES:
        m.errors.append(f"mode must be one of {', '.join(MODES)}")
    m.mutates = bool(data.get("mutates", m.mode == "agent"))
    m.permissions = [str(p) for p in (data.get("permissions") or [])]
    bad = [p for p in m.permissions if p not in PERMISSIONS]
    if bad:
        m.errors.append(f"unknown permission(s) {', '.join(bad)}; valid: {', '.join(PERMISSIONS)}")
    m.requires = [str(r) for r in (data.get("requires") or [])]
    missing = [r for r in m.requires if importlib.util.find_spec(re.split(r"[<>=!~\[ ]", r)[0].replace("-", "_")) is None]
    if missing:
        m.errors.append(f"missing Python package(s): {', '.join(missing)} (pip install {' '.join(missing)})")
    m.argument_hint = str(data.get("argument-hint") or "")
    if not m.body.strip():
        m.errors.append("SKILL.md has no instructions after the frontmatter")
    return m


def content_hash(folder: Path) -> str:
    """Hash of every file in the skill (trust is bound to exactly this content: any change asks again)."""
    h = hashlib.sha256()
    n = size = 0
    for p in sorted(folder.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            n += 1
            size += p.stat().st_size
            if n > MAX_FILES or size > MAX_BYTES:
                h.update(b"too-large")
                break
            h.update(str(p.relative_to(folder)).encode() + p.read_bytes())
    return h.hexdigest()


def commands_of(manifest: Manifest) -> Dict[str, Tuple[str, str]]:
    """{command name: (description, prompt template)} from commands/*.md."""
    out: Dict[str, Tuple[str, str]] = {}
    d = manifest.dir / "commands"
    for f in sorted(d.glob("*.md")) if d.is_dir() else []:
        data, body = parse_frontmatter(f.read_text(errors="replace"))
        if body.strip() and NAME_RX.match(f.stem):
            out[f.stem] = (str(data.get("description") or f.stem), body)
    return out


# ------------------------------------------------------------------ what a skill's Python gets
class Context:
    """The safe doorway for a skill's Python: everything goes through atun's jail, permission gate, approvals and audit.
    Undeclared powers are refused (declare them in SKILL.md `permissions:`)."""

    def __init__(self, sess, manifest: Manifest):
        self._sess, self._m = sess, manifest
        self.root = Path(sess.root)
        self.skill_dir = manifest.dir

    def _need(self, perm: str) -> None:
        if perm not in self._m.permissions:
            raise PermissionError(f"skill {self._m.name!r} did not declare the permission {perm!r} in SKILL.md")

    def read(self, path: str, max_chars: int = 100_000) -> str:
        f = self._sess.resolve(path)
        if self._sess.policy.decide("Read", self._sess.rel(f), str(f)) == "deny":
            raise PermissionError(f"reading {self._sess.rel(f)} is denied by a permission rule")
        return f.read_text(errors="replace")[:max_chars]

    def write(self, path: str, text: str) -> str:
        self._need("write-files")
        from atun.tools.files import apply_write
        f = self._sess.resolve(path, "write")
        return apply_write(self._sess, path, f.read_text(errors="replace") if f.exists() else None, text, f)

    def run(self, command: str) -> str:
        self._need("run-commands")
        from atun.tools.shell import gated_run
        return gated_run(self._sess, command)

    def http_get(self, url: str) -> str:
        self._need("network")
        from atun.tools.web import Web
        return Web(opener=self._sess.web_opener).get(url)

    def ask_model(self, prompt: str) -> str:
        if self._sess.model_call is None:
            raise RuntimeError("no model available here")
        return self._sess.model_call(prompt)

    def log(self, message: str) -> None:
        self._sess.log("skill", skill=self._m.name, message=str(message)[:300])


@dataclass
class ToolDef:
    name: str
    summary: str
    tool: Any


class Api:
    """Handed to `register(api)` in skill.py."""

    def __init__(self, sess, manifest: Manifest, hooked: Callable):
        self._sess, self._m, self._hooked = sess, manifest, hooked
        self.tools: List[ToolDef] = []

    def tool(self, name: Optional[str] = None, summary: str = "") -> Callable:
        """Decorator: the function becomes a tool the model can load and call. Its first parameter may be `ctx` (a Context, hidden from the
        model); the other parameters, with their type hints, are the tool's arguments; the docstring is what the model reads."""
        def deco(fn: Callable) -> Callable:
            tool_name = re.sub(r"[^a-z0-9_]", "_", f"{self._m.name}_{name or fn.__name__}".lower())[:60]
            doc = (fn.__doc__ or summary or fn.__name__).strip()
            self.tools.append(ToolDef(tool_name, (summary or doc.splitlines()[0])[:140], _build_tool(fn, tool_name, doc, lambda: Context(self._sess, self._m), self._hooked)))
            return fn
        return deco


def _build_tool(fn: Callable, name: str, doc: str, make_ctx: Callable[[], Context], hooked: Callable) -> Any:
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    takes_ctx = bool(params) and params[0].name == "ctx"
    if takes_ctx:
        params = params[1:]

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return str(fn(make_ctx(), *args, **kwargs) if takes_ctx else fn(*args, **kwargs))
        except PermissionError as e:
            return f"DENIED: {e}"
        except Exception as e:                           # a skill's bug comes back to the model as text, never crashes the turn
            return f"error: {type(e).__name__}: {str(e)[:300]}"
    wrapper.__signature__ = sig.replace(parameters=params)           # type: ignore[attr-defined]
    wrapper.__annotations__ = {k: v for k, v in getattr(fn, "__annotations__", {}).items() if k != "ctx"}
    wrapper.__name__ = name
    wrapper.__doc__ = doc
    final = hooked(wrapper)
    # Python 3.14 (PEP 649): functools.wraps no longer copies __annotations__, so the schema builder saw no parameter types and failed with
    # KeyError. Pin them on the callable the tool is actually built from (harmless on older Pythons).
    final.__annotations__ = dict(wrapper.__annotations__)
    return StructuredTool.from_function(func=final, name=name, description=doc)


def load_python(sess, manifest: Manifest, hooked: Callable) -> List[ToolDef]:
    """Import <skill>/skill.py fresh and run register(api). Raises on any error (the manager records it and carries on)."""
    path = manifest.dir / "skill.py"
    spec = importlib.util.spec_from_file_location(f"atun_skill_{manifest.name.replace('-', '_')}", path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load skill.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "register"):
        raise ImportError("skill.py must define `def register(api):`")
    api = Api(sess, manifest, hooked)
    module.register(api)
    return api.tools


# ------------------------------------------------------------------ scaffolding
SKILL_MD = '''---
name: {name}
description: One line saying what this skill does and when to use it
mode: instructions
permissions: []
---
# {name}

Instructions for the model, in plain markdown. They are read when the skill runs (the model calls `skill("{name}", "<arguments>")`).
Say WHEN to use it, the STEPS to follow, and what a good result looks like. Point at other files in this folder if you need them.
'''
SKILL_PY = '''"""Optional Python for the skill: tools the model can load. Declared permissions in SKILL.md decide what `ctx` may do."""


def register(api):
    @api.tool(summary="count the words in a project file")
    def word_count(ctx, path: str) -> str:
        """Count the words in a file of the project (read-only)."""
        return str(len(ctx.read(path).split()))
'''
COMMAND_MD = '''---
description: Say hello (an example slash command)
---
Greet the user in one friendly sentence and mention the project folder name. Extra words from the user: $ARGUMENTS
'''


def scaffold(folder: Path, name: str) -> List[Path]:
    if not NAME_RX.match(name):
        raise ValueError("name: lowercase letters, digits and hyphens only (max 40)")
    if folder.exists():
        raise FileExistsError(f"{folder} already exists")
    (folder / "commands").mkdir(parents=True)
    files = [(folder / "SKILL.md", SKILL_MD.format(name=name)), (folder / "skill.py", SKILL_PY), (folder / "commands" / "hello.md", COMMAND_MD)]
    for p, text in files:
        p.write_text(text)
    return [p for p, _t in files]
