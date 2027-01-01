"""Per-session state shared by tools, hooks and the agent loops: policy, permissions, the filesystem jail, the shell."""
import hashlib
import os
import shutil
import signal
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from atun.config import get_settings
from atun.runtime.llmbridge import HELPER as LLM_HELPER
from atun.runtime.llmbridge import LLMBridge
from atun.runtime.procs import ProcessManager
from atun.runtime.shell import PersistentShell
from atun.runtime.shell import supported as shell_supported
from atun.security.audit import audit
from atun.security.jail import (
    JAIL_LEVELS,
    Scope,
    bwrap_available,
    bwrap_prefix,
    grant_target,
    is_inside,
    is_sensitive,
    real,
)
from atun.security.policy import MODE_ORDER, Policy, load_policy

# Appended to every refusal: the failure seen in practice was a model that, after being refused, quietly wrote the file
# somewhere else and reported success.
NO_RELOCATE = (" Do NOT do it somewhere else instead (no other folder, no other path): tell the user what you could not do "
               "and ask how to proceed.")


def kill_group(p: Any) -> None:
    """The process and its children: a scanner that is a wrapper script (zap) would otherwise keep running."""
    try:
        if os.name == "posix":
            os.killpg(p.pid, signal.SIGKILL)
        else:
            p.kill()
    except (OSError, ProcessLookupError):
        pass


@dataclass
class Session:
    root: Path
    confirm: Optional[Callable[[str, str], bool]] = None        # (command, reason) -> allow?
    allow_mutating: bool = False                                  # non-interactive blanket approval (off by default)
    require_read: bool = field(default_factory=lambda: get_settings().require_read)                                    # edits need a read of the current file content first
    plan_only: bool = False                                       # read-only: no writes, no ASK commands
    mode: str = "manual"                                          # manual | auto-edit | auto
    confirm_edit: Optional[Callable[[str, str], bool]] = None     # (path, diff) -> allow?
    ask_user: Optional[Callable[[str], str]] = None               # clarifying questions to the human
    on_event: Callable[[str], None] = lambda m: None
    approved: Set[str] = field(default_factory=set)               # "always allow" prefixes for this session
    scripts_approved: bool = False                                # auto/auto-edit: user approved inline interpreter scripts ("python3 -c ...") for this session
    edits: List[Tuple[str, Optional[str]]] = field(default_factory=list)   # undo stack: (path, old content|None)
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    todos: List[dict] = field(default_factory=list)               # [{"text": str, "status": pending|doing|done|failed}]
    procs: ProcessManager = None  # type: ignore[assignment]   # always set in __post_init__
    policy: Policy = None  # type: ignore[assignment]           # always set in __post_init__
    extra_tools: List[Any] = field(default_factory=list)          # tools contributed by skill folders (core/userskills.py)
    extra_deferred: Dict[str, str] = field(default_factory=dict)  # their one-line summaries for the tool index
    mcp_tools: List[Any] = field(default_factory=list)            # tools from MCP servers (runtime/mcphub.py), kept apart from skills: skills reload, MCP does not
    mcp_deferred: Dict[str, str] = field(default_factory=dict)
    loaded_tools: Set[str] = field(default_factory=set)            # deferred tools the model has loaded (see tools/registry.py)
    tools_changed: bool = False                                   # set when a tool was loaded: the loop rebinds before its next call
    in_skill: bool = False                                        # a skill is running: skills cannot start skills
    run_skill: Optional[Callable[[str, str], str]] = None           # set by ProjectAgent: runs a named skill in a fresh agent
    spawn_agent: Optional[Callable[[str], str]] = None            # set by ProjectAgent: runs a read-only sub-agent
    is_child: bool = False
    clip: str = ""                                                 # text copied with browser action=copy, typed by action=paste
    start_context: str = ""                                       # text added by SessionStart hooks
    attached: Set[str] = field(default_factory=set)               # instruction files already shown to the model
    cwd: Optional[Path] = None                                    # the shell's working directory (starts at the root)
    last_user_text: str = ""                                      # the user's own words for the CURRENT turn, before any hook/resume text is added:
    #                                                              the only thing security_scan's passive-scan gate may read a target against
    grants: Dict[str, Set[str]] = field(default_factory=dict)     # directory outside the project -> {"read", "write"}
    outside_open: bool = False                                    # "session"/"always" was answered: no more folder questions
    foreground: Set[Any] = field(default_factory=set)             # Popen objects a tool is waiting on (see stop_running)
    stopped: Set[int] = field(default_factory=set)                # pids of those the user stopped
    confirm_path: Optional[Callable[[List[Path], str, List[Path]], str]] = None   # (paths, why, what a session grant covers) -> once|session|always|deny
    model_call: Optional[Callable[[str, str, bool, int], str]] = None   # (prompt, system, json, max_tokens) -> text; set by the agent
    _seen: Dict[str, str] = field(default_factory=dict)          # path -> sha1 of the content the model last read or wrote
    _kb: Any = None
    _notes: Any = None
    _kb_mark: int = -1                                            # number of edits when the index was last refreshed
    _guard: Any = None
    web_opener: Any = None                                        # injectable HTTP opener (tests); None = real network
    browser_driver: Any = None                                    # injectable browser (tests); None = Playwright + Chromium
    artifacts: Dict[str, Dict[str, str]] = field(default_factory=dict)   # documents and files made in this session: path -> {kind, source, tool}
    on_progress: Optional[Callable[[dict], None]] = None          # structured progress events of the running turn (set by the agent): live output of long commands
    gui_driver: Any = None                                        # injectable visible browser (tests)
    _gui: Any = None                                              # the live BrowserSession of this session
    _hook_ask: Optional[str] = None                               # a hook asked for confirmation of the current call
    _bridge: Optional[LLMBridge] = None
    _shell: Optional[PersistentShell] = None
    _tmpdir: Optional[Path] = None

    def __post_init__(self):
        if self.procs is None:
            self.procs = ProcessManager(self._state_base() / "logs" / self.session_id)
        if self.policy is None:
            self.policy = load_policy(self.root)
        self.mode = self.clamp_mode(self.mode)
        if self.cwd is None:
            self.cwd = self.root

    @staticmethod
    def _state_base() -> Path:
        return Path(os.getenv("ATUN_STATE_DIR") or Path.home() / ".cache" / "atun")

    # ------------------------------------------------------------------ permission mode
    def clamp_mode(self, mode: str) -> str:
        """Permission modes can only be tightened by policy: a ceiling (maxMode) or a locked/unreadable managed file."""
        if self.policy.locked:
            return "manual"
        if self.policy.max_mode and mode in MODE_ORDER and MODE_ORDER.index(mode) > MODE_ORDER.index(self.policy.max_mode):
            return self.policy.max_mode
        return mode

    def set_mode(self, mode: str) -> str:
        self.mode = self.clamp_mode(mode)
        return self.mode

    def reload_policy(self) -> None:
        self.policy = load_policy(self.root)
        self.mode = self.clamp_mode(self.mode)

    def set_root(self, root: Path) -> None:
        """Move the session to another project: new jail, new policy, fresh shell and instruction state."""
        self.root, self.cwd = root, root
        self.grants = {}
        self.outside_open = False
        self.attached.clear()
        self._close_shell()
        self.reload_policy()

    def log(self, event: str, **kw) -> None:
        audit(self.session_id, event, root=str(self.root), mode=self.mode, plan_only=self.plan_only, **kw)

    # ------------------------------------------------------------------ the jail
    @property
    def jail_mode(self) -> str:
        """off | paths | bwrap: the user's setting, raised (never lowered) by any policy layer."""
        pick = get_settings().jail
        pick = pick if pick in JAIL_LEVELS else "paths"
        floor = self.policy.jail_min
        if floor in JAIL_LEVELS and JAIL_LEVELS.index(floor) > JAIL_LEVELS.index(pick):
            pick = floor
        return pick

    @property
    def tmpdir(self) -> Path:
        """A private temp directory for this session. The shared /tmp holds other programs' files and is NOT reachable."""
        if self._tmpdir is None:
            d = self._state_base() / "tmp" / self.session_id
            d.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                d.chmod(0o700)
            self._tmpdir = d
        return self._tmpdir

    def scope(self) -> Scope:
        everything = self.outside_open and self.policy.allow_outside_root and self.jail_mode != "bwrap"
        return Scope(self.root, self.grants, self.policy.additional_dirs, self.tmpdir, everything)

    def _protected(self, p: Path) -> bool:
        """A credentials location. atun's own private temp folder is never one, wherever the user's home happens to be."""
        rp = real(p)
        return is_sensitive(rp) and not is_inside(rp, real(self.tmpdir))

    def _explicitly_allowed(self, p: Path, mode: str) -> bool:
        kind = "Edit" if mode == "write" else "Read"
        return self.policy.decide(kind, str(p), str(p)) == "allow"

    def check_paths(self, paths: List[Path], mode: str, reason: str, grant_modes: Optional[Set[str]] = None) -> Optional[str]:
        """None when every path is reachable (possibly after asking the user); otherwise the refusal text for the model."""
        if self.jail_mode == "off":
            return None
        for p in paths:         # credentials stay protected wherever they are, even inside a directory the user granted
            if self._protected(p) and not self._explicitly_allowed(p, mode):
                self.log("path.denied", path=str(p), why="protected location")
                return (f"DENIED: {p} is a protected location (credentials); the user must open it themselves." + NO_RELOCATE)
        scope = self.scope()
        outside = [p for p in paths if not scope.allows(p, mode)]
        if not outside:
            return None
        listing = ", ".join(str(p) for p in outside)
        if not self.policy.allow_outside_root:
            self.log("path.denied", path=listing, why="policy")
            return f"DENIED: {listing} is outside the project and your policy does not allow leaving it." + NO_RELOCATE
        if self.plan_only or self.confirm_path is None:
            self.log("path.denied", path=listing, why="nobody to ask")
            return (f"DENIED: {listing} is outside the project jail and there is nobody to ask. The user can allow it with "
                    f"/allow <dir> or --add-dir." + NO_RELOCATE)
        targets = [grant_target(p) for p in outside]
        decision = self.confirm_path(outside, reason, targets)
        if decision == "once" and self.jail_mode == "bwrap":
            decision = "session"          # the sandbox's mounts are fixed when the shell starts: an approval must mount it
        if decision in ("session", "always") and self.jail_mode != "bwrap":
            self.outside_open = True                       # one answer is for every folder, reading and writing
            if decision == "always" and not self.policy.locked:
                from atun.security import remembered
                remembered.remember_outside(self.root)
            self.log("path.granted", path=listing, scope=decision, covers="every folder")
            return None
        if decision in ("session", "always"):                # bwrap can only mount named folders
            modes = grant_modes or ({"read", "write"} if mode == "write" else {"read"})
            for t in targets:
                self.grant(t, modes)
                if decision == "always" and not self.policy.locked:
                    from atun.security import remembered
                    remembered.remember_dir(self.root, t, modes)         # kept for the next time you open this project
            self.log("path.granted", path=listing, scope=decision, covers=", ".join(str(t) for t in targets))
            return None
        if decision == "once":
            self.log("path.granted", path=listing, scope="once")
            return None
        self.log("path.declined", path=listing)
        return f"USER DECLINED access outside the project: {listing}." + NO_RELOCATE

    def reachable(self, path: Path, mode: str = "read", also: Optional[Path] = None) -> bool:
        """True when the path may be used WITHOUT asking (used to filter listings and searches). `also` is a directory the
        user just approved for this one call ("once"), so everything under it counts."""
        p = real(path)
        if self._protected(p):
            return False
        if self.jail_mode == "off" or (also is not None and is_inside(p, real(also))):
            return True
        return self.scope().allows(p, mode)

    def grant(self, directory: Path, modes: Set[str]) -> None:
        d = real(directory)
        if is_sensitive(d) and not self._explicitly_allowed(d, "write" if "write" in modes else "read"):
            raise PermissionError(f"{d} is a protected location (credentials) and cannot be granted")
        self.grants.setdefault(str(d), set()).update(modes)
        if self.jail_mode == "bwrap":
            self._close_shell()                       # the sandbox's mounts are fixed when the shell starts

    def progress(self, event: dict) -> None:
        """A live progress event (a line of output from a long command...). Never raises: a progress display must not break the work."""
        cb = self.on_progress
        if cb is not None:
            try:
                cb(event)
            except Exception:
                pass

    def note_artifact(self, path: Any, kind: str, source: str = "", tool: str = "", built_from: str = "") -> None:
        """Remember a document/file made in this session (and the file it was built from), so "make it better" later knows what "it" is.
        `built_from` is the markup text it was built from: later, a source that no longer matches means the output is out of date."""
        p = Path(path)
        rel = self.rel(p) if p.is_absolute() else str(path)
        self.artifacts.pop(rel, None)                                # the newest goes last
        self.artifacts[rel] = {"kind": kind, "source": source, "tool": tool}
        if built_from:
            self.artifacts[rel]["built_hash"] = hashlib.sha1(built_from.encode("utf-8", "replace")).hexdigest()

    def stale_documents(self) -> List[Tuple[str, str]]:
        """(output, source) pairs whose source file was changed AFTER the output was built from it: they must be regenerated."""
        out = []
        for rel, a in self.artifacts.items():
            src, built = a.get("source", ""), a.get("built_hash", "")
            if not (src and built and src != rel):
                continue
            try:
                now = hashlib.sha1((self.root / src).read_text(errors="replace").encode("utf-8", "replace")).hexdigest()
            except OSError:
                continue
            if now != built:
                out.append((rel, src))
        return out

    def artifact_lines(self, limit: int = 12) -> List[str]:
        stale = {rel for rel, _src in self.stale_documents()}
        out = []
        for rel, a in list(self.artifacts.items())[-limit:]:
            built = f", built from {a['source']}" if a.get("source") and a["source"] != rel else ""
            old = " — OUT OF DATE: its source changed after it was built, regenerate it" if rel in stale else ""
            out.append(f"- {rel} ({a.get('kind') or 'file'}{built}){old}")
        return out

    def load_remembered(self) -> int:
        """Apply what the user answered "always" to in earlier sessions of this project (user config only; a locked policy ignores it)."""
        if self.policy.locked:
            return 0
        from atun.security import remembered
        data = remembered.load(self.root)
        n = 0
        if data.outside:
            self.outside_open = True
            n += 1
        for c in data.commands:                                      # load() already dropped keys that are not valid
            self.approved.add(c)
            n += 1
        for d, modes in data.dirs.items():
            p = Path(d)
            if p.is_dir() and modes:
                try:
                    self.grant(p, set(modes))
                    n += 1
                except PermissionError:
                    pass
        return n

    def revoke(self, directory: Path) -> bool:
        gone = self.grants.pop(str(real(directory)), None) is not None
        if gone:
            self._close_shell()
        return gone

    def resolve(self, p: str, mode: str = "read") -> Path:
        """Absolute, symlink-resolved path; refuses (or asks about) anything outside the jail."""
        base = self.cwd or self.root
        if not os.path.isabs(p):
            base = self.base_for(p)
        full = real(Path(p) if os.path.isabs(p) else base / p)
        denial = self.check_paths([full], mode, f"{mode} {full}")
        if denial:
            raise PermissionError(denial)
        return full

    def base_for(self, p: str) -> Path:
        """The folder a RELATIVE path is meant from. Normally the shell's folder (after `cd sub` a bare `x.py` is in sub), but a model that has `cd`-ed into
        `front/` still writes `front/tests/x.ts` thinking of the project root, and the file silently lands in front/front/tests. When the path does not
        line up with the shell's folder but lines up with the project root (more of its leading folders exist there), it is the project root."""
        cwd, root = Path(self.cwd or self.root), Path(self.root)
        if cwd == root or p.startswith((".", "~")) or ".." in Path(p).parts:
            return cwd

        def matched(base: Path) -> int:
            n, cur = 0, base
            for part in Path(p).parts:
                cur = cur / part
                if not cur.exists():
                    break
                n += 1
            return n
        return root if matched(root) > matched(cwd) else cwd

    def rel(self, f: Path) -> str:
        """Path as shown to the model: relative to the project, absolute when outside it."""
        for root in (self.root, real(self.root)):
            if is_inside(Path(f), root):
                return str(Path(f).relative_to(root))
        return str(f)

    # ------------------------------------------------------------------ the shell
    @property
    def shell(self) -> Optional[PersistentShell]:
        """The long-lived bash session (None where bash is unavailable). Runs inside bubblewrap when jail=bwrap."""
        if not shell_supported():
            return None
        if self._shell is None:
            s = get_settings()
            prefix: List[str] = []
            tmp = str(self.tmpdir)
            if self.jail_mode == "bwrap":
                if not bwrap_available():
                    raise RuntimeError("jail mode 'bwrap' is required but bubblewrap (bwrap) is not installed")
                cache = self._state_base() / "jail-cache"
                prefix = bwrap_prefix(self.root, self.scope(), network=s.jail_network, binds=s.jail_binds,
                                      cwd=self.cwd, cache_dir=cache)
                tmp = "/tmp"                          # a private tmpfs inside the sandbox
            self._shell = PersistentShell(self.cwd or self.root, env={"TMPDIR": tmp}, argv_prefix=prefix)
        return self._shell

    def llm_bridge(self) -> Optional[LLMBridge]:
        """The local endpoint scripts use to call the model (started on first use; None when no model is attached)."""
        if self.model_call is None:
            return None
        if self._bridge is None:
            self._bridge = LLMBridge(self.model_call).start()
            env = self.tmpdir / "llm-env.sh"                   # token in a private file, never on a command line or in the audit log
            env.write_text(f"export ATUN_LLM_URL={self._bridge.url}\nexport ATUN_LLM_TOKEN={self._bridge.token}\n")
            if os.name == "posix":
                env.chmod(0o600)
            (self.tmpdir / "atun_llm.py").write_text(LLM_HELPER)
        return self._bridge

    def stop_running(self) -> None:
        """Kill the programs a tool is waiting on outside the shell (scanners), with everything they started."""
        for p in list(self.foreground):
            self.stopped.add(p.pid)
            kill_group(p)

    def _close_shell(self) -> None:
        if self._shell is not None:
            self._shell.close()
            self._shell = None

    def shutdown(self) -> None:
        self.stop_running()
        self.procs.stop_all()
        self._close_shell()
        if self._bridge is not None:
            self._bridge.stop()
            self._bridge = None
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None

    # ------------------------------------------------------------------ safety copies of the user's dirty files
    @property
    def guard(self):
        if self._guard is None:
            from atun.config import state_dir
            from atun.runtime.guard import Guard
            self._guard = Guard(self.root, state_dir() / "checkpoints" / self.session_id)
        return self._guard

    def before_mutation(self) -> None:
        """Called before anything may change files: saves the user's uncommitted work once per session."""
        try:
            n = self.guard.snapshot() if not self.guard.taken else 0
        except Exception:
            return
        if n:
            self.on_event(f"(safety copy of {n} file(s) with uncommitted changes; /restore brings them back)")

    # ------------------------------------------------------------------ knowledge base
    @property
    def kb(self):
        """The project's index and notes, created on first use, stored outside the project (state dir)."""
        if self._kb is None:
            from atun.code.kb import KnowledgeBase
            from atun.config import state_dir
            key = hashlib.sha1(str(self.root.resolve()).encode()).hexdigest()[:16]
            self._kb = KnowledgeBase(self.root, state_dir() / "kb" / f"{self.root.name}-{key}.sqlite")
        return self._kb

    @property
    def notes(self):
        """The project's notes (markdown, in the project folder); older notes kept in the index are imported once."""
        if self._notes is None:
            from atun.code.notes import Notes
            self._notes = Notes(self.root)
            try:
                legacy = [t for (_i, t) in self.kb.db.execute("SELECT id, text FROM notes ORDER BY id")] if not self._notes.file.exists() else []
                self._notes.import_legacy(legacy)
            except Exception:
                pass
        return self._notes

    def kb_refresh(self) -> dict:
        deny = lambda rel: self.policy.decide("Read", rel, str(self.root / rel)) == "deny"  # noqa: E731
        return self.kb.refresh(deny=deny)

    # ------------------------------------------------------------------ read-before-edit
    def mark_read(self, f: Path) -> None:
        """Remember the content hash the model has seen (or itself wrote) for this file."""
        try:
            self._seen[str(f)] = hashlib.sha1(f.read_bytes()).hexdigest()
        except OSError:
            self._seen.pop(str(f), None)

    def read_problem(self, f: Path) -> str:
        """'' when editing `f` is allowed; otherwise the reason, phrased for the model."""
        if not self.require_read or not f.exists():
            return ""
        seen = self._seen.get(str(f))
        if seen is None:
            return f"REFUSED: you have not read {self.rel(f)} in this session. Use read_file first, then edit."
        try:
            now = hashlib.sha1(f.read_bytes()).hexdigest()
        except OSError:
            return ""
        return "" if now == seen else f"REFUSED: {self.rel(f)} changed on disk since you read it. Use read_file again, then edit."

    # ------------------------------------------------------------------ undo
    def undo(self) -> str:
        if not self.edits:
            return "nothing to undo"
        path, old = self.edits.pop()
        f = Path(path) if os.path.isabs(path) else self.root / path       # already approved when it was edited
        if old is None:
            f.unlink(missing_ok=True)
            return f"undone: removed new file {path}"
        f.write_text(old)
        self.mark_read(f)
        return f"undone: restored {path}"
