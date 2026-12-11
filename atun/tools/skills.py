"""skill_create: the model (or a person talking to it) creates a skill folder: instructions, optional Python tools, optional slash commands.

The same structure `/skill new` scaffolds (see atun/skill.py and docs/md/SKILLS.md), but written from what was asked for and CHECKED before
anything is saved: valid name, a one-line description, known permissions, Python that parses and defines `register(api)`, commands that are
real templates. Where it may write is decided by `scope`:

  project  <project>/.atun/skills/<name>/   written like any edit (diff, approval per mode, undo). Loads only after the user trusts it.
  repo     <project>/skills/<name>/         same, and meant to be committed so everyone who uses the repository gets it. Same trust rule.
  user     ~/.atun/skills/<name>/           loads WITHOUT a trust step, so it always asks the person first, even in auto mode, and is refused
                                            when nobody can be asked (a server)."""
import ast
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.tools import tool

from atun.code.skillspec import MODES, NAME_RX, PERMISSIONS
from atun.config import atun_home
from atun.runtime.session import Session
from atun.tools.files import apply_write

SCOPES = ("project", "repo", "user")
RISKY_IMPORTS = {"subprocess": "run-commands", "socket": "network", "urllib": "network", "requests": "network", "httpx": "network", "os.system": "run-commands"}


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def check_python(code: str) -> Tuple[List[str], List[str]]:
    """(errors, warnings) for a skill.py: it must parse and define register(api); imports that bypass ctx are named so they can be declared and routed through it."""
    errors, warnings = [], []
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"skill.py has a syntax error at line {e.lineno}: {e.msg}"], []
    if not any(isinstance(n, ast.FunctionDef) and n.name == "register" and len(n.args.args) >= 1 for n in tree.body):
        errors.append("skill.py must define `def register(api):` at the top level")
    used = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            used |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            used.add(n.module.split(".")[0])
        elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "os" and n.attr in ("system", "popen"):
            used.add("os.system")
    for mod, perm in RISKY_IMPORTS.items():
        if mod in used:
            warnings.append(f"skill.py uses `{mod}` directly: that bypasses atun's gate. Declare permissions: [{perm}] and call ctx.{'run' if perm == 'run-commands' else 'http_get'}(...) instead")
    tools = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and any(
        isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "tool" or isinstance(d, ast.Attribute) and d.attr == "tool" for d in n.decorator_list)]
    if not tools:
        warnings.append("skill.py registers no tool (no `@api.tool()` function): it has no effect")
    for fn in tools:
        if not ast.get_docstring(fn):
            warnings.append(f"tool `{fn.name}` has no docstring: the docstring is what the model reads to decide when to call it")
    return errors, warnings


def build_files(name: str, description: str, instructions: str, python_code: str, commands: Dict[str, Any], mode: str, permissions: List[str]) -> Tuple[Dict[str, str], List[str], List[str]]:
    """{relative path: text}, errors, warnings. Nothing is written here."""
    errors, warnings = [], []
    if not NAME_RX.match(name or ""):
        errors.append("name: lowercase letters, digits and hyphens only, starting with a letter or digit (max 40)")
    description = _one_line(description)
    if not description:
        errors.append("description: one line saying what the skill does and when to use it (it is what the model reads to choose a skill)")
    elif len(description) > 200:
        warnings.append("description is long: keep it under ~100 characters, it is shown in every request")
    if not (instructions or "").strip():
        errors.append("instructions: the plain-markdown steps the model follows when the skill runs")
    if mode not in MODES:
        errors.append(f"mode: one of {', '.join(MODES)}")
    bad = [p for p in permissions if p not in PERMISSIONS]
    if bad:
        errors.append(f"unknown permission(s) {', '.join(bad)}; valid: {', '.join(PERMISSIONS)}")
    files: Dict[str, str] = {}
    head = [f"name: {name}", f"description: {description}", f"mode: {mode}"]
    if permissions:
        head.append(f"permissions: [{', '.join(permissions)}]")
    files["SKILL.md"] = "---\n" + "\n".join(head) + f"\n---\n{instructions.strip()}\n"
    if python_code.strip():
        py_errors, py_warnings = check_python(python_code)
        errors += py_errors
        warnings += py_warnings
        files["skill.py"] = python_code.rstrip() + "\n"
        declared_needed = [p for p in ("run-commands", "network", "write-files") if re.search({"run-commands": r"ctx\.run\(", "network": r"ctx\.http_get\(", "write-files": r"ctx\.write\("}[p], python_code)]
        missing = [p for p in declared_needed if p not in permissions]
        if missing:
            errors.append(f"skill.py calls ctx features that need permissions not declared: {', '.join(missing)} (add them to `permissions`)")
    for cmd, spec in (commands or {}).items():
        if not NAME_RX.match(str(cmd)):
            errors.append(f"command {cmd!r}: lowercase letters, digits and hyphens only")
            continue
        desc, template = (spec.get("description", ""), spec.get("prompt", "")) if isinstance(spec, dict) else ("", str(spec))
        if not template.strip():
            errors.append(f"command {cmd!r} has an empty prompt")
            continue
        if "$ARGUMENTS" not in template:
            warnings.append(f"command /{cmd} never uses $ARGUMENTS: whatever the user types after it is ignored")
        files[f"commands/{cmd}.md"] = f"---\ndescription: {_one_line(desc) or _one_line(template)[:80]}\n---\n{template.strip()}\n"
    return files, errors, warnings


def make_skill_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def skill_create(name: str, description: str, instructions: str, python_code: str = "", commands: Optional[Dict[str, Any]] = None, scope: str = "project",
                     mode: str = "instructions", permissions: Optional[List[str]] = None, overwrite: bool = False) -> str:
        """Create a SKILL: a folder other people (and you) can run later. instructions = the markdown steps the model follows (when to use it, the steps, what a good result looks like). python_code (optional) = a skill.py with `def register(api):` adding tools: `@api.tool(summary=...)` on `def my_tool(ctx, arg: str) -> str:` with a docstring; ctx.read(path) is free, ctx.write / ctx.run / ctx.http_get need permissions=[write-files|run-commands|network]; never import subprocess/requests directly. commands (optional) = {"name": "prompt text using $ARGUMENTS"} or {"name": {"description": "...", "prompt": "..."}}: slash commands. mode=instructions (the model follows them with its own tools) or agent (a fresh agent runs them). scope=project (.atun/skills, this project), repo (skills/, committed for everyone) or user (~/.atun/skills, asks the person). Project and repo skills load after the user runs /skill trust NAME. Never overwrites unless overwrite=true."""
        if sess.plan_only:
            return "plan mode: writing is disabled. Describe the skill you would create instead."
        if scope not in SCOPES:
            return f"error: scope must be one of {', '.join(SCOPES)}"
        perms = [p.strip() for p in (permissions if isinstance(permissions, list) else str(permissions or "").split(",")) if str(p).strip()]
        if isinstance(commands, str):
            try:
                commands = json.loads(commands)
            except ValueError:
                return "error: commands must be an object {name: prompt}"
        files, errors, warnings = build_files(name, description, instructions, python_code, commands or {}, mode, perms)
        if errors:
            return "NOT CREATED. Fix and call skill_create again:\n" + "\n".join(f"- {e}" for e in errors)
        base = {"project": sess.root / ".atun" / "skills", "repo": sess.root / "skills", "user": atun_home() / "skills"}[scope]
        folder = base / name
        if folder.exists() and not overwrite:
            return f"REFUSED: {folder} already exists. Pass overwrite=true only if the user asked to replace it."
        written: List[str] = []
        if scope == "user":
            summary = f"create the skill {name!r} in {folder} ({', '.join(files)}). It loads with no trust step, and skill.py (if any) runs inside atun."
            if sess.confirm_edit is None or not sess.confirm_edit(str(folder), summary + "\n\n" + files["SKILL.md"][:1500]):
                return "USER DECLINED, or there is nobody to ask: a user-level skill always needs the person's approval. Use scope=project, or ask them to run /skill new."
            for rel, text in files.items():
                p = folder / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
                written.append(str(p))
        else:
            for rel, text in files.items():
                p = folder / rel
                old = p.read_text(errors="replace") if p.exists() else None
                if old is not None:
                    sess.mark_read(p)
                msg = apply_write(sess, sess.rel(p), old, text, p)
                if not msg.startswith(("edited", "created", "wrote")) and not p.exists():
                    return f"stopped at {rel}: {msg}"
                written.append(sess.rel(p))
        sess.log("skill_create", name=name, scope=scope, files=list(files))
        trust = ("" if scope == "user" else f"\nIt does NOT load yet: the user must review it and run `/skill trust {name}` (trust is bound to these exact files). Tell them that.")
        return (f"created skill {name!r} ({scope}): " + ", ".join(written) + trust
                + (("\n[WARNINGS: " + "; ".join(warnings) + "]") if warnings else ""))

    return [skill_create]
