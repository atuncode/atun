"""Skill folders at work: discovery in ~/.atun/skills, <repo>/skills and <repo>/.atun/skills, trust, registration, hot reload.

Order of precedence when names clash: project (.atun/skills) > repo (skills/) > user (~/.atun/skills). Skills of the user are trusted;
skills that come with a repository run code from it, so each one needs the user's one-time trust, bound to its exact content (any change
asks again). A broken skill is listed with its error and never takes atun down."""
import json
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from atun.config import atun_home
from atun.skill import Manifest, commands_of, content_hash, load_manifest, load_python
from atun.tools.hooking import make_hooked
from atun.tools.registry import CORE, DEFERRED

CAP_INDEX = 1500


class UserSkills:
    def __init__(self, sess):
        self.sess = sess
        self.skills: Dict[str, Manifest] = {}
        self.bad: List[Manifest] = []
        self.untrusted: List[Manifest] = []
        self.commands: Dict[str, Tuple[str, str, str]] = {}          # command -> (skill, description, prompt template)
        self.errors: Dict[str, str] = {}
        self.tool_owner: Dict[str, str] = {}                          # tool name -> the skill that registered it (a name prefix is ambiguous: "doc" vs "doc-tools")
        self._sig: Optional[tuple] = None

    # ------------------------------------------------------------------ discovery
    def roots(self) -> List[Tuple[str, Path]]:
        root = Path(self.sess.root)
        return [("user", atun_home() / "skills"), ("repo", root / "skills"), ("project", root / ".atun" / "skills")]

    def scan(self) -> List[Tuple[str, Path]]:
        out = []
        for source, d in self.roots():
            if d.is_dir():
                out += [(source, f.parent) for f in sorted(d.glob("*/SKILL.md"))]          # a folder only counts when it has a SKILL.md
        return out

    def signature(self) -> tuple:
        sig = []
        for _s, folder in self.scan():
            for p in [folder / "SKILL.md", folder / "skill.py", *sorted((folder / "commands").glob("*.md"))]:
                try:
                    sig.append((str(p), p.stat().st_mtime_ns))
                except OSError:
                    pass
        return tuple(sig)

    # ------------------------------------------------------------------ trust (repo and project skills only)
    def _trust_file(self) -> Path:
        return atun_home() / "trust.json"

    def _trust_key(self, m: Manifest) -> str:
        return f"{Path(self.sess.root).resolve()}|{m.source}|{m.name}"

    def is_trusted(self, m: Manifest) -> bool:
        if m.source == "user":
            return True
        try:
            return json.loads(self._trust_file().read_text()).get(self._trust_key(m)) == content_hash(m.dir)
        except (OSError, ValueError):
            return False

    def trust(self, name: str) -> bool:
        for m in self.untrusted:
            if m.name == name:
                try:
                    data = json.loads(self._trust_file().read_text())
                except (OSError, ValueError):
                    data = {}
                data[self._trust_key(m)] = content_hash(m.dir)
                self._trust_file().parent.mkdir(parents=True, exist_ok=True)
                self._trust_file().write_text(json.dumps(data, indent=1))
                self.load()
                return True
        return False

    # ------------------------------------------------------------------ loading
    def load(self) -> None:
        self.skills, self.bad, self.untrusted, self.commands, self.errors, self.tool_owner = {}, [], [], {}, {}, {}
        self.sess.extra_tools, self.sess.extra_deferred = [], {}
        hooked = make_hooked(self.sess)
        builtin = set(CORE) | set(DEFERRED)
        for source, folder in self.scan():
            m = load_manifest(folder, source)
            if not m.ok:
                self.bad.append(m)
                continue
            if not self.is_trusted(m):
                self.untrusted.append(m)
                continue
            for old in [k for k, v in self.skills.items() if k == m.name]:                 # a later source (project > repo > user) replaces an earlier one
                self._forget(old)
            self.skills[m.name] = m
            try:
                self.sess.grant(folder, {"read"})                                        # the instructions may point at files in the folder
            except Exception:
                pass
            for cmd, (desc, template) in commands_of(m).items():
                self.commands[cmd] = (m.name, desc, template)
            if m.has_code:
                try:
                    for td in load_python(self.sess, m, hooked):
                        if td.name in builtin:
                            self.errors[m.name] = f"tool name {td.name!r} clashes with a built-in tool"
                            continue
                        self.sess.extra_tools.append(td.tool)
                        self.tool_owner[td.name] = m.name
                        self.sess.extra_deferred[td.name] = f"{td.summary} [skill {m.name}]"
                except Exception as e:                                                  # skill.py is someone's code: contain its failures
                    self.errors[m.name] = f"{type(e).__name__}: {str(e)[:200]}"
        self._sig = self.signature()

    def _forget(self, name: str) -> None:
        self.skills.pop(name, None)
        self.commands = {c: v for c, v in self.commands.items() if v[0] != name}
        mine = {t for t, owner in self.tool_owner.items() if owner == name}
        self.sess.extra_tools = [t for t in self.sess.extra_tools if t.name not in mine]
        self.sess.extra_deferred = {k: v for k, v in self.sess.extra_deferred.items() if k not in mine}
        self.tool_owner = {t: o for t, o in self.tool_owner.items() if o != name}

    def refresh(self) -> bool:
        """Reload when a skill file changed since the last load (checked at the start of every turn: a handful of stat calls)."""
        if self._sig is not None and self.signature() == self._sig:
            return False
        self.load()
        return True

    # ------------------------------------------------------------------ what the model and the user see
    def index_line(self) -> str:
        """Static text for the system prompt (empty when there are no skills)."""
        if not self.skills:
            return ""
        text = "; ".join(f"{m.name} ({m.description[:100]})" for m in self.skills.values())
        return f"\nYour own skills (folders of instructions; run one with skill(name, arguments)): {text[:CAP_INDEX]}."

    def describe(self) -> str:
        lines = [f"- {m.name} [{m.source}]: {m.description}" + (f"  (tools: {', '.join(t.name for t in self.sess.extra_tools if self.tool_owner.get(t.name) == m.name)})"
                                                                if m.has_code else "") for m in self.skills.values()]
        lines += [f"- {m.name} [{m.source}]: NOT LOADED, needs your trust: /skill trust {m.name}" for m in self.untrusted]
        lines += [f"- {m.name} [{m.source}]: NOT LOADED, {'; '.join(m.errors)}" for m in self.bad]
        lines += [f"- {n}: python problem, tools not loaded: {e}" for n, e in self.errors.items()]
        return "\n".join(lines)

    def run(self, name: str, args: str, run_agent: Callable[[str], str]) -> str:
        m = self.skills[name]
        files = sorted(p.name for p in m.dir.iterdir() if p.name != "SKILL.md")[:12]
        if m.mode == "agent":
            return run_agent(f"{m.body}\n\nArguments: {args or '(none)'}")
        return (f"[skill {name}] Follow these instructions using your tools. Arguments: {args or '(none)'}\n\n{m.body}\n\n"
                f"(skill folder: {m.dir}" + (f"; other files: {', '.join(files)}" if files else "") + ")")
