"""The interactive agentic terminal: command loop and slash commands."""
import atexit
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from atun.code.languages import LANGS, available, by_extension, get_lang
from atun.config import get_settings
from atun.core.activity import STATUS_QUESTION, describe_tool, fmt_duration, working_phrase
from atun.core.agent import STOP_REASONS, ProjectAgent
from atun.core.loop import Hangup
from atun.core.product import NAMES, Product
from atun.core.script import run_code, run_task
from atun.core.sessions import list_sessions, load_session, save_session
from atun.llm.ollama import ensure_ready, loaded_info
from atun.runtime.session import Session
from atun.security.hooks import run_hooks
from atun.security.permissions import has_inline_script, is_compound, prefix_key, script_session_ok
from atun.security.policy import trust_project
from atun.security.remembered import auto_session_keys, compound_keys, key_for, remember_command, remember_key
from atun.tools.files import syntax_check
from atun.tools.planning import render_todos, todo_view
from atun.tools.registry import make_tools
from atun.tools.shell import detect_test_command, exit_code, gated_run, project_dir, with_cd
from atun.ui import paste, usage_view
from atun.ui.dock import Dock
from atun.ui.jobs import Approvals, JobManager
from atun.ui.markdown import render_markdown, strip_line_numbers
from atun.ui.menus import (
    CYCLE,
    MODE_HELP,
    MODES,
    choose_directory,
    choose_model,
    choose_provider,
    load_state,
    menu,
    offer_native_variant,
    save_state,
)
from atun.ui.paste import (
    CYCLE_KEY,
    EXPAND_KEY,
    USAGE_KEY,
    answer_or_park,
    bind_mode_key,
    install_completion,
    is_command,
    looks_like_unknown_command,
    prefill,
    read_message,
    with_file_hints,
)
from atun.ui.render import clear_screen, cyan, dim, green, red, yellow
from atun.ui.status import StatusLine, fmt_tokens
from atun.ui.transcript import Transcript, expand_press, header

BUSY_OK = {"status", "tell", "stop", "fg", "bg", "jobs", "job", "kill", "troupe", "steps", "out", "expand", "view", "export", "help", "quota", "usage", "cost", "verbose", "exit", "quit", "q", "dirs", "allow", "revoke", "todo", "approvals", "permissions"}
CONTINUE_WORDS = re.compile(r"(continue|go on|keep going|carry on|resume|retry|try again|proceed)[.!]?", re.I)

HELP = """ask anything in plain language; the agent reads your code, analyzes, proposes, edits, tests and debugs.

  /mode [name|number|next]     show the modes and switch (manual, auto-edit, auto, plan); Shift+Tab / Alt+M / Alt+Tab cycle
  /usage [days]                 DeepSeek balance, requests, tokens and cost with graphs (also Ctrl+U; Ctrl+U again closes)
  /plan [on|off]                read-only: investigate and propose, change nothing
  /fix [cmd]                    run tests (auto-detected), let the model fix, re-run... until they pass
  /undo                         undo the last edit        /diff   list files changed this session
  /test [cmd]                   just run the tests
  /status                       model, GPU use, project, mode
  /build <spec>                 plan a whole project, then build it task by task with tests
  /todo   /ps   /logs <name> [n]   /stop <name|all>    tasks and background processes
  /cd <dir>                     change project root
  /dirs   /allow <dir> [rw]   /revoke <dir|outside>   /jail [off|paths|bwrap]   filesystem access outside the project
  /approvals [add <cmd>|forget <x|all>]   what you answered "always" to in this project (a program such as pytest, or a command)
  Ctrl+C while it works         it KEEPS working: ask it anything, /tell <instruction>, /bg leave it running, /stop
  /bg <task>   /jobs   /job N   /kill N   background agents: their own conversation, they never ask you anything
  /bg --fork --name <name> <task>   /troupe   /tell <name> <msg>   a named agent that inherits this conversation and can ask for approval
  /status   /fg   /tell <text>   /stop    what it is doing, watch it, steer it, stop it
  /continue [what to change]    resume a turn that stopped early (Ctrl+C, a limit, a crash, failing checks); also: type "continue"
  /restart                      fresh shell, model connection, tools and skills; the conversation stays
  /compact [focus]              summarize the conversation to free context (also automatic)
  /rewind [n]                   undo this session's edits and conversation back to before turn n
  /sessions   /resume [id]      list or resume saved sessions        /cost   token usage
  /model [local|claude|gpt|gemini|atun]  show or switch the model (a number, a name, or claude:<id> / gpt:<id>);  /login  /logout  keys;  /quota   API usage today
  /think [off|on|low|high|max]  DeepSeek thinking: off answers directly; higher is slower and bills more output
  /reset                        forget the conversation
  /script <task>                single-file generate -> run -> fix loop (/lang, /langs, /show, /save, /load, /run)
  /product <idea> | status | next | approve | redo X   idea -> requirements -> architecture -> contracts, each phase checked by code and approved by you
  /verify [off|fast|full]       checks run by code after a turn that changed code (syntax, lint, tests, claims)
  /skills   /skill <name> [args]   /diagrams   the workflows the model can also run itself (product, fix, build, diagrams)
  /notes [add|forget]   /tools   /export [file]      project notes, the tool list, a Markdown transcript of this session
  /view <file>                  show a file (Markdown is rendered)
  /out [n|a-b|all]   /steps   /verbose   expand the last turn's steps (also Ctrl+O, even while it works: then it follows the rest expanded); one step or a range
  while it works: just type (your message is queued for it), Ctrl+C twice stops it, /tell <text> sends an instruction, /bg leaves it running
  /export [html] [file]   save the conversation as Markdown, or as a web page where every step is click-to-expand
  /restore [file|all]           bring back your uncommitted files from the safety copy taken before the agent's first change
  /help   /exit
"""


def _resume(agent: ProjectAgent, sess: Session, which: Optional[str]) -> None:
    """Continue the latest session here (`-c`), or a chosen one (`-r [ID]`)."""
    try:
        if which and which != "pick":
            agent.resume(load_session(which))
        else:
            found = list_sessions(sess.root)
            if not found:
                print(dim("  no saved session for this directory; starting fresh"))
                return
            pick = 0 if not which else menu("Resume which session?", [m.label() for m in found[:12]], 0)
            agent.resume(load_session(found[pick].id))
        print(green(f"  resumed: {agent.title or agent.session_id} ({len(agent.history)} messages)"))
    except (OSError, ValueError, KeyError) as e:
        print(red(f"  could not resume: {e}"))


def start_warmup(agent: ProjectAgent, say: Any) -> Optional[threading.Thread]:
    """Pre-process the static prompt prefix in the background so the first request does not wait ~15 s for it."""
    if os.getenv("ATUN_WARM", "true").lower() in ("0", "false", "no", "off"):
        return None

    def work():
        try:
            secs = agent.warm()
            say(f"model prompt warmed up in {secs:.0f}s")
        except Exception as e:  # warming is an optimisation; a failure must never reach the user as an error
            say(f"(warm-up skipped: {type(e).__name__})")

    t = threading.Thread(target=work, daemon=True, name="atun-warmup")
    t.start()
    return t


def _offer_trust(sess: Session) -> None:
    """A project's own allow-rules and hooks are ignored until the user approves exactly that set."""
    pending = sess.policy.pending_trust
    if not pending:
        return
    print(yellow("\nThis project ships settings that would change what runs WITHOUT asking:"))
    for rule in pending.get("allow", []):
        print(f"  allow rule : {rule}")
    for event, groups in pending.get("hooks", {}).items():
        for g in groups:
            for h in (g.get("hooks", []) if isinstance(g, dict) else []):
                print(f"  hook ({event}, matcher {g.get('matcher') or '*'}): {h.get('command', '?')}")
    try:
        ok = input("Trust them for this project? [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        ok = False
    if ok:
        trust_project(sess.root, pending)
        sess.reload_policy()
        print(green("  trusted (asked again if the project changes these settings)"))
    else:
        print(dim("  not trusted: those rules and hooks stay off"))


def _use_remembered(mem: dict) -> bool:
    """Apply the folder's remembered mode, provider and model without asking (they were the default last time).
    False when they cannot be used (Gemini without a key): the usual menus run instead."""
    from atun.config import CLOUD_DEFAULT_MODELS, cloud_model_key, get_api_key, saved_state
    if mem.get("provider") == "gemini" and not get_api_key("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        return False
    if mem.get("provider") == "anthropic" and not get_api_key("ANTHROPIC_API_KEY"):
        return False
    if mem.get("provider") == "deepseek" and not get_api_key("DEEPSEEK_API_KEY"):
        return False
    if mem.get("provider") == "openai":
        from atun.llm.factory import is_openai_cloud
        if is_openai_cloud() and not get_api_key("OPENAI_API_KEY"):
            return False
    if mem.get("provider") == "atun-model" and not (get_api_key("ATUN_REMOTE_TOKEN") and saved_state("remote_url")):
        return False                                  # the Atun model login is gone: the usual menus run instead
    which = (mem.get("gemini_models") or "gemini pool") if mem.get("provider") == "gemini" else mem.get("model", "?")
    leftover = mem.get("provider") in ("anthropic", "openai", "deepseek") and mem.get("model") == saved_state("model")   # a local model's name
    if leftover:
        os.environ.pop("ATUN_MODEL", None)
        which = saved_state(cloud_model_key(mem["provider"])) or CLOUD_DEFAULT_MODELS[mem["provider"]]
    print(f"\n{cyan('Using last time:')} mode {green(mem.get('mode', 'manual'))} · {mem.get('provider', 'ollama')} · {which} "
          f"{dim('(/mode and /model change it)')}")
    os.environ["ATUN_PROVIDER"] = mem.get("provider", "ollama")
    if not leftover and mem.get("provider") in ("ollama", "atun-model", "anthropic", "openai", "deepseek") and mem.get("model"):
        os.environ["ATUN_MODEL"] = mem["model"]
    if mem.get("gemini_models"):
        os.environ["ATUN_GEMINI_MODELS"] = mem["gemini_models"]
    return mem.get("mode") in MODES


def show_verification(rep) -> None:
    """What the controller itself checked after the turn (code, not the model's claim)."""
    if rep is None:
        return
    for ok, line in rep.render():
        print(green("  " + line) if ok else (red("  " + line) if line.startswith("✗") else yellow("  " + line)))


def show_changes(changes: list) -> None:
    """What the turn really did to the files (from git, so it holds even when the model's summary does not)."""
    if not changes:
        return
    label = {"+": green("new    "), "~": yellow("changed"), "-": red("deleted"), "=": dim("clean  ")}
    print(dim("  files touched this turn:"))
    for mark, path in changes[:25]:
        print(f"    {label.get(mark, mark)} {path}")
    if len(changes) > 25:
        print(dim(f"    ... and {len(changes) - 25} more"))


def loaded_info_names() -> list:
    from atun.llm import ollama as ollama_mod  # late lookup: tests and plugins can replace it
    return ollama_mod.loaded_names(get_settings().ollama_url)


def banner_status(sess: Session, short: bool = False) -> str:
    s = get_settings()
    if s.provider == "gemini":
        from atun.llm.factory import gemini_models
        which = " + ".join(gemini_models()) if short else "gemini " + " + ".join(gemini_models())
    elif s.provider == "atun-model":
        which = f"Atun model · {s.model}"
    elif s.provider in ("anthropic", "openai", "deepseek"):
        from atun.llm.catalog import NAMES
        which = f"{NAMES[s.provider]} · {s.model}"
    else:
        which = s.model if short else f"model {s.model}"
    if short:
        return which
    return f"{cyan('atun')} · {which} · {sess.mode} · {sess.root}"


def repl(root: Optional[Path] = None, mode: Optional[str] = None, plan: bool = False, start_model: bool = True,
         confirm_dir: bool = True, model: Optional[str] = None, continue_last: bool = False,
         resume: Optional[str] = None, llm: Any = None, add_dirs: Optional[list] = None) -> int:
    state = load_state()
    interactive = confirm_dir                       # -y skips every question
    threaded = bool(interactive and sys.stdin.isatty() and sys.stdout.isatty()) or os.getenv("ATUN_THREADED") == "1"     # turns run in a worker thread
    start = (root or Path.cwd()).resolve()
    if confirm_dir:
        chosen = choose_directory(start, state.get("last_dir"), state.get("confirmed_dirs"))
        if chosen is None:
            return 0
        start = chosen
    elif not start.is_dir():
        print(red(f"not a directory: {start}"))
        return 1
    mem = (state.get("projects") or {}).get(str(start)) or {}
    remembered = False
    if interactive and mem and start_model and llm is None and not model and mode is None and "ATUN_PROVIDER" not in os.environ:
        remembered = _use_remembered(mem)
    if interactive and start_model and llm is None and not model and "ATUN_PROVIDER" not in os.environ:
        choose_provider(state)
        state = load_state()
    if model:
        os.environ["ATUN_MODEL"] = model
    elif start_model and interactive and get_settings().provider == "ollama" and not remembered:
        choose_model(state)
    elif state.get("model") and "ATUN_MODEL" not in os.environ and get_settings().provider in ("ollama", "atun-model"):   # a cloud provider has its own
        os.environ["ATUN_MODEL"] = state["model"]
    if start_model and interactive and get_settings().provider == "ollama" and not remembered:
        offer_native_variant(state)
    if mode is None and remembered:
        mode = mem["mode"]
    if mode is None:
        saved = state.get("mode", "manual")
        mode = MODES[menu("Permission mode", [f"{m:<10} {dim(MODE_HELP[m])}" for m in MODES],
                          MODES.index(saved) if saved in MODES else 0)] if interactive else saved
        save_state(mode=mode)
    s = get_settings()                               # re-read after the model choice
    sess = Session(root=start, mode=mode, plan_only=plan)

    def remember_choices() -> None:
        """Per-folder memory of mode, provider and model, plus the last folder: next start offers them again."""
        if not interactive:
            return
        cur = get_settings()
        projects = dict(load_state().get("projects") or {})
        projects[str(start)] = {"mode": sess.mode, "provider": cur.provider, "model": cur.model,
                                "gemini_models": os.getenv("ATUN_GEMINI_MODELS", "")}
        save_state(projects=projects, last_dir=str(start))
    remember_choices()
    if interactive:
        loaded = sess.load_remembered()
        if loaded:
            print(dim(f"  {loaded} remembered approval(s) for this project (/approvals lists them, /approvals forget <x|all>)"))

    status = StatusLine(enabled=None if os.getenv("ATUN_STATUS", "true").lower() not in ("0", "false", "no", "off") else False,
                        fun=os.getenv("ATUN_FUN", "true").lower() not in ("0", "false", "no", "off"), color=dim)
    warm: dict = {"t": None}
    status.note = lambda: "Warming up the model (first request only)" if warm["t"] and warm["t"].is_alive() else ""

    mode_tip: dict = {}

    def ask_line(prompt: str) -> str:
        """input() for a question of the agent. A key that submits the line (Ctrl+U usage, Ctrl+O, the mode key) is not an answer: its control
        character counts as blank, so it used to read as an empty reply ("no"). Do what the key does and ask again."""
        while True:
            a = input(prompt)
            if not a.startswith((USAGE_KEY, EXPAND_KEY, CYCLE_KEY)):
                return a
            if a.startswith(USAGE_KEY):
                usage_view.show()
                dock.reframe()
            if a[1:]:                                          # what was typed comes back on the question; the message box keeps its own text
                kept = paste.PENDING.get("text")
                prefill(a[1:])
                paste.PENDING.pop("text", None)
                if kept:
                    paste.PENDING["text"] = kept

    def confirm_cmd(cmd: str, reason: str) -> bool:
        with status.suspended():
            print(f"\n  {yellow('? run:')} {cmd}\n    {dim(reason)}")
            if sess.mode != "auto" and not mode_tip.get("shown") and not sess.policy.locked:
                mode_tip["shown"] = True                       # once: people in auto-edit think they are in auto and wonder why it keeps asking
                print(dim(f"    (mode is {sess.mode}: it asks about commands. /mode auto, or Shift+Tab, runs local commands without asking; cloud changes and destructive ones still ask)"))
            try:
                keep = not sess.policy.locked
                compound = is_compound(cmd)
                ckeys = (compound_keys(cmd) if keep else None) if compound else None
                if compound:                                   # a pipeline/list: 'always' remembers each of its non-read-only parts (when every one can be)
                    narrow, wide = (", ".join(f'"{k}"' for k in ckeys) if ckeys else ""), ""
                else:
                    narrow, wide = (key_for(cmd) if keep else ""), (key_for(cmd, True) if keep else "")
                script_ok = (compound and keep and sess.mode in ("auto", "auto-edit") and not sess.scripts_approved
                            and has_inline_script(cmd) and script_session_ok(cmd))
                if compound and not narrow:
                    if script_ok:
                        menu_text = ("[y]es once / [n]o / [s]ession: allow inline scripts like this for the rest of the session "
                                     "(destructive, secret and infrastructure commands still ask every time)")
                        valid = {"y", "yes", "n", "no", "s", "session"}
                    else:
                        menu_text = "[y]es once / [n]o   (asked every time: it has a redirect to a file, substitution or a script in it)"
                        valid = {"y", "yes", "n", "no"}
                else:
                    menu_text = ("[y]es once / [n]o / [s]ession / " + (f'[a]lways in this project: {narrow}' if compound else
                                 f'[a]lways in this project: "{narrow}"' if narrow else "[a]lways (this session only: too risky to remember)")
                                 + (f" / [p]rogram: every `{wide}` command" if wide and wide != narrow else ""))
                    valid = {"y", "yes", "n", "no", "s", "session", "a", "always", "p", "program"}
                for _try in range(3):
                    a = answer_or_park(ask_line(f"    allow? {menu_text}: "), valid)
                    if a in valid or a == "":
                        break
                    print(dim(f"    that was not one of the choices (arrow keys and other keys are not answers): type one of {', '.join(sorted(x for x in valid if len(x) == 1))}"))
                else:
                    a = "n"
            except (EOFError, KeyboardInterrupt):
                return False
        if a in ("s", "session") and script_ok:
            sess.scripts_approved = True
            print(dim("    (auto mode: inline scripts approved for this session. Destructive, secret and infrastructure commands still ask every time)"))
            return True
        if a in ("p", "program") and wide and wide != narrow:
            sess.approved.add(wide)
            if remember_command(sess.root, cmd, wide=True):
                print(dim(f"    remembered for this project: every `{wide}` command  (/approvals forget {wide})"))
            return True
        if compound and ckeys and a in ("a", "always", "s", "session"):
            for k in ckeys:
                sess.approved.add(k)
                if a in ("a", "always") and remember_key(sess.root, k):
                    print(dim(f"    remembered for this project: {k}  (/approvals forget {k})"))
            return True
        if a in ("a", "always", "s", "session", "p", "program"):
            sess.approved.add(prefix_key(cmd))
            if a in ("a", "always", "p", "program") and narrow and remember_command(sess.root, cmd):
                print(dim(f"    remembered for this project: {narrow}  (/approvals forget {narrow})"))
            return True
        if a in ("y", "yes") and sess.mode == "auto" and not sess.policy.locked:       # auto mode: one yes lets the work go on (destructive things still ask every time)
            keys = auto_session_keys(cmd)
            if keys:
                sess.approved.update(keys)
                print(dim("    (auto mode: approved for this session: " + ", ".join(f"`{k}`" for k in keys)
                          + ". Deleting, secret reads, `terraform apply`, `git push`, `rm -rf` and system installs still ask every time)"))
        return a in ("y", "yes")

    def confirm_edit(path: str, diff: str) -> bool:
        with status.suspended():
            print(f"\n  {yellow('? edit:')} {path}")
            for ln in diff.splitlines():
                print("    " + (green(ln) if ln.startswith("+") and not ln.startswith("+++") else
                                red(ln) if ln.startswith("-") and not ln.startswith("---") else dim(ln)))
            try:
                for _try in range(3):
                    a = answer_or_park(ask_line("    apply? [y]es / [n]o / [a]ll edits this session: "), {"y", "n", "a", "yes", "no", "all"})
                    if a in ("y", "yes", "n", "no", "a", "all", ""):
                        break
                    print(dim("    that was not one of the choices: type y, n or a"))
                else:
                    a = "n"
            except (EOFError, KeyboardInterrupt):
                return False
        if a in ("a", "all"):
            sess.set_mode("auto-edit")                    # policy may cap this (maxMode / locked)
            return True
        return a in ("y", "yes")

    def ask_user(q: str) -> str:
        with status.suspended():
            print(f"\n  {cyan('? atun asks:')} {q}")
            try:
                return ask_line("    > ").strip()
            except (EOFError, KeyboardInterrupt):
                return ""

    def confirm_path(paths, reason: str, targets=None) -> str:
        with status.suspended():
            print(f"\n  {yellow('? outside the project jail:')} {', '.join(str(p) for p in paths)}\n    {dim(reason)}")
            covers = ", ".join(str(t) + ("/" if t.is_dir() else "") for t in (targets or paths))
            every = "every folder outside the project; credentials stay blocked"
            try:
                menu_text = ("[s]ession (the sandbox mounts it; covers " + covers + ") / [a]lways in this project / [n]o") if sess.jail_mode == "bwrap" \
                    else f"[o]nce / [s]ession / [a]lways in this project (s and a cover {every}) / [n]o"
                a = ask_line(f"    allow? {menu_text}: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return "deny"
        return ("always" if a in ("a", "always") and not sess.policy.locked else "session" if a in ("s", "session", "a", "always")
                else "once" if a in ("o", "once", "y", "yes") else "deny")

    approvals = Approvals()                          # a worker that is detached waits here for the user instead of prompting over what they type
    sess.confirm = approvals.wrap(confirm_cmd, "run a command")
    sess.confirm_edit = approvals.wrap(confirm_edit, "apply an edit")
    sess.ask_user = approvals.wrap(ask_user, "answer a question")
    sess.confirm_path = approvals.wrap(confirm_path, "reach a folder outside the project")
    def session_event(m: str) -> None:
        if m.startswith("$ ") and tr.current is not None and tr.collapsed:
            return                                       # the step header already shows the command
        if m.startswith(("---", "+++", "@@", "+", "-")):
            if tr.add_diff(m):
                status.write("      " + (green(m) if m.startswith("+") else red(m) if m.startswith("-") else dim(m)))
            return
        if m.startswith("Todo list:"):                   # the task list with each item's current status: one aligned line per item, coloured by state
            head, *rows = m.split("\n")
            status.write("  " + cyan(head))
            for row in rows:
                status.write(("  " + (green(row) if "✔" in row[:8] else yellow(row) if "◐" in row[:8] else red(row) if "✗" in row[:8] else row)))
            return
        status.write("  " + dim(m))
    sess.on_event = session_event
    for d in add_dirs or []:                          # --add-dir: directories the user pre-approved for this session
        try:
            sess.grant(Path(d).expanduser(), {"read", "write"})
        except PermissionError as e:
            print(red(f"--add-dir {d}: {e}"))

    if interactive:
        clear_screen()                               # the welcome takes the screen; everything after it scrolls
    from atun.ui.welcome import welcome
    print(welcome(sess.root, sess.mode, s.provider, banner_status(sess, short=True), tool_count=len(make_tools(sess))))
    print(dim(f"  {sess.mode}: {MODE_HELP[sess.mode]}"))
    if start_model:
        def pull(model: str) -> bool:
            return input(f"  pull {model} now? [y/N] ").strip().lower() in ("y", "yes")
        t0 = time.time()
        if ensure_ready(lambda m: print(dim(f"  {m}")), pull):
            if s.provider == "ollama":
                print(green(f"  ✓ model loaded ({time.time() - t0:.0f}s)"))
        else:
            print(red("  ✗ model not ready: commands work, but the agent will fail"))

    install_completion()
    bind_mode_key()
    atexit.register(sess.shutdown)                   # never leave servers running behind us
    if interactive:
        _offer_trust(sess)
    sess.start_context = run_hooks(sess, "SessionStart", source="startup").context
    agent = ProjectAgent(sess, persist=True, llm=llm)
    if interactive:
        for um in list(agent.userskills.untrusted):
            print(yellow(f"\n  skill '{um.name}' from this repository [{um.source}]: {um.description}"))
            print(dim(f"  folder: {um.dir}   declares: {', '.join(um.permissions) or 'no extra permissions'}" + ("   runs Python code (skill.py)" if um.has_code else "")))
            if input("  trust it (load its tools and commands)? [y/N] ").strip().lower() in ("y", "yes"):
                agent.userskills.trust(um.name)
        agent._build()
    if continue_last or resume:
        _resume(agent, sess, resume)
    if start_model and llm is None and s.provider == "ollama":
        print(dim("  warming up the prompt in the background; you can start typing"))
        warm["t"] = start_warmup(agent, lambda m: status.write(dim(f"  {m}")))
    lang, code, attempts = "python", "", s.max_attempts

    tr = Transcript()

    def say(m):  # agent progress; tool steps are drawn from structured events instead (collapsed, numbered)
        if m.startswith("→ ") or m.startswith("  ← "):
            return
        if m.startswith("Todo list:"):                    # the same renderer as a task-list update: same indent, same colours
            session_event(m)
            return
        status.write(dim(f"  {m}"))

    def on_progress(ev: dict) -> None:
        status.update(ev)
        kind = ev.get("type")
        if kind == "model_start":
            live.update(text=0, think=0, t0=time.time(), said=False)
        elif kind == "model_tokens":                      # the reply is being generated: the footer counts tokens as they come
            live["text"], live["think"] = int(ev.get("text_chars", 0)), int(ev.get("think_chars", 0))
        elif kind == "model_end":
            live["text"] = live["think"] = 0
        elif kind == "assistant_text":                    # what the model says as it works (next to a tool call): shown, not hidden in the step list
            live["said"] = True
            status.write(f"  {cyan('›')} " + dim(" ".join(str(ev.get("text", "")).split())[:400]))
        elif kind == "user_note":                         # your queued message has reached it
            status.write(dim(f"  ↳ the agent has read your message: {str(ev.get('text', ''))[:70]}"))
        if kind == "tool_start":
            started = tr.begin(ev.get("name", "?"), ev.get("args", {}) or {})
            label = header(started.name, started.args)
            if not live.get("said") and started.name != "run_shell":                      # the model did not say what it is doing: the step line says it in plain words
                label = describe_tool(started.name, started.args)                          # (one line per step: this used to be a "↳ ..." line plus the "●" line)
            status.write(f"  {cyan('●')} {dim(f'[{started.n}]')} {label}")
        elif kind == "tool_log":                          # an installer (or other helper) ran during this step: keep its output, expandable
            step = tr.attach(str(ev.get("title", "log")), str(ev.get("text", "")))
            lines = len(str(ev.get("text", "")).splitlines())
            if step is not None:
                status.write(f"    {dim('⎿')} {green('✓') if ev.get('ok') else red('✗')} {dim(str(ev.get('title', '')) + f' · {lines} lines (Ctrl+O or /out {step.n} shows the output)')}")
        elif kind == "tool_end":
            if tr.current is None:
                tr.begin(ev.get("name", "?"), ev.get("args", {}) or {})
            done, good, summary, excerpt, hidden = tr.finish(str(ev.get("output", "")))
            if hidden:
                status.write(dim(f"      … {hidden} more diff lines (/out {done.n})"))
            status.write(f"    {dim('⎿')} " + (green("✓ ") if good else red("✗ ")) + (dim(summary) if good else red(summary)))
            for l in excerpt:
                status.write(red(f"        {l}"))
            if not tr.collapsed:
                for l in done.output.strip().splitlines()[:40]:
                    status.write(dim(f"        {l}"))

    def working(fn, *a, **kw):
        """Run something that calls the model, with the live status line and a token/time summary afterwards."""
        status.start()
        agent.progress_callback = on_progress
        try:
            return fn(*a, **kw)
        finally:
            agent.progress_callback = None
            print(dim(f"  ✓ {status.stop()}"))

    def show_steps(steps: list, limit: int = 40) -> None:
        """Print the full output of tool steps (what /out and Ctrl+O show); Markdown files the agent read are rendered."""
        for st in steps:
            if st.name in ("read_file", "doc_read") and str(st.args.get("path", "")).lower().endswith((".md", ".markdown")):
                print(dim(f"[{st.n}] {header(st.name, st.args)}"))
                print(render_markdown(strip_line_numbers(st.output)))
            else:
                print(tr.full(st, limit))
            print()

    jobs = JobManager()
    turn: dict = {"job": None, "before": 0, "waiting_said": None, "told": False}      # the conversation's own turn while it runs detached
    live: dict = {"on": False, "queued": 0, "text": 0, "think": 0, "t0": 0.0}      # a turn running with the input box free (see run_agent): live steps, queued messages, tokens being generated

    def busy() -> bool:
        j = turn["job"]
        return j is not None and j.alive

    def show_turn(answer: str) -> None:
        print("\n" + (green("✔ Finished") if agent.last_stop in ("", "done") else yellow("■ Stopped")) + dim(" " + "─" * 40))
        print(render_markdown(answer))
        show_changes(agent.last_changes)
        show_verification(agent.last_verification)
        if agent.last_stop not in ("", "done"):
            why = STOP_REASONS.get(agent.last_stop, agent.last_stop)
            print(yellow(f"  stopped early: {why}.") + dim("  /continue (or just type: continue) resumes it · /continue <what to change> · /restart resets the runtime"))
        err = (agent.last.error if agent.last is not None else "") or ""
        if agent.last_stop == "model_error" and get_settings().provider == "atun-model" and re.search(r"\b401\b|nauthori[sz]ed|token", err, re.I):
            print(yellow("\n  the server did not accept your login (token expired, revoked or wrong): log in again"))
            from atun.llm.setup_provider import run_setup_atun
            if run_setup_atun() == 0:
                print(green("  logged in again: type `continue` to go on where it stopped"))
        if len(tr.steps) > turn["before"]:
            print(dim(f"  {len(tr.steps) - turn['before']} steps · Ctrl+O (or /out) expands them · /out N one step, /out 3-7 a range · /verbose always expanded · /export html: click to expand"))

    def show_failure(e: BaseException) -> None:
        if isinstance(e, KeyboardInterrupt):                # (the loop handles Ctrl+C itself and keeps the work; this catches it elsewhere, e.g. in verification)
            sess._close_shell()
            agent.last_stop = "interrupted"
            print(red("\n  interrupted") + dim("  the work so far is kept: /continue resumes it"))
        else:
            agent.last_stop = agent.last_stop if agent.last_stop not in ("", "done") else "crashed"
            print(red(f"error: {type(e).__name__}: {e}"))
            print(dim("the work so far is kept: /continue retries. If the model is not answering: is Ollama running? try /status, /restart"))

    def finish_turn(job) -> None:
        """The outcome of a turn that ran in a worker: printed exactly as a foreground turn prints it."""
        agent.progress_callback = None
        approvals.detached = False
        approvals.release_all()
        print(dim(f"  ✓ {status.stop()}") + (dim(f"  ({live['queued']} message{'s' if live['queued'] != 1 else ''} you typed were passed to it)") if live["queued"] else ""))
        turn["job"], turn["told"] = None, False
        live["on"], live["queued"] = False, 0
        dock.stop_word = "exit"
        dock.fast_tick = False
        status.defer = False
        if job.error is None:
            show_turn(job.result)
        else:
            show_failure(job.error)

    def side_input(line: str) -> Optional[str]:
        """What the user types while the agent works: a control word, an instruction for it, or a question about it.
        None = stay in the conversation with it; 'watch' / 'detach' / 'stop' = what to do next."""
        t = line.strip()
        low = t.lower()
        if not t:
            return "watch"
        if low in ("/stop", "stop"):
            print(dim("  stopping: what was done so far is kept, /continue resumes it later"))
            agent.cancel()
            approvals.release_all()
            return "stop"
        if low in ("/bg", "/detach", "bg"):
            return "detach"
        if low in ("/fg", "/watch"):
            return "watch"
        if low.startswith(("/tell ", "tell ")):
            sent = agent.steer(t.split(" ", 1)[1].strip())
            print(dim("  → sent: it sees this before its next step" if sent else "  (nothing is running, so there is nobody to tell)"))
            return None
        if low == "/status":
            print(agent.activity.report(sess.todos))
            return None
        if t.startswith("/"):
            print(dim("  while it works: ask anything about it · /tell <instruction> · /status · /bg leave it running · /fg watch it · /stop"))
            return None
        if STATUS_QUESTION.search(t[:90]) or t.endswith("?"):      # phrased as a question: answer it, don't touch the running turn
            print(agent.side_answer(t))
            print(dim("  (it keeps working. /tell <text> passes an instruction to it · Enter = keep watching)"))
            return None
        # Anything else is an instruction, same as /tell <text>: it must reach the running turn, not be silently answered
        # as a side question and dropped (that used to happen here unconditionally for any plain text).
        print(dim("  → sent: it sees this before its next step" if agent.steer(t) else "  (it just finished: send that again as a new message)"))
        return None

    def work_menu(job) -> str:
        """Ctrl+C while the agent works does NOT stop it: it keeps going, and the user can ask what it is doing, steer it, leave it in the
        background or stop it. Returns 'watch' (go on waiting for it), 'detach' (the prompt is free) or 'stop'."""
        status.defer = True                                   # its output waits while the user reads and types here
        pressed = [0, 0.0]
        try:
            with status.suspended():
                print("\n" + cyan("● It keeps working in the background.") +
                      dim("  Ask me anything about it · /tell <instruction> · /bg leave it running · /stop stop it · Enter keep watching"))
                print(dim(agent.activity.report(sess.todos)))
                while job.alive:
                    try:
                        line = read_line()
                    except KeyboardInterrupt:                 # Ctrl+C again: twice in a row stops it
                        if time.time() - pressed[1] < 4 and pressed[0]:
                            return side_input("/stop") or "stop"
                        pressed[0], pressed[1] = 1, time.time()
                        print(dim("  (Ctrl+C once more to stop it; anything else goes on)"))
                        continue
                    except EOFError:
                        return "watch"
                    status.defer = True
                    if line.startswith(USAGE_KEY):
                        usage_screen(line[1:])
                        continue
                    if line.startswith((CYCLE_KEY, EXPAND_KEY, "\x00")):
                        continue
                    if dock.active and line.strip():
                        dock.echo(line)
                    act = side_input(line)
                    if act:
                        return act
                return "watch"
        finally:
            status.flush()

    def supervise(job) -> str:
        """Wait for a turn running in its worker thread. Ctrl+C opens the menu instead of killing it. 'done' = it finished (or was stopped),
        'detached' = it keeps running while the prompt is free."""
        approvals.detached = False
        while True:
            try:
                while not job.done.wait(0.2):
                    approvals.serve()                         # questions it parked while it was detached are asked now
                return "done"
            except Hangup:                                    # the terminal closed: stop it cleanly, the session is saved by the caller
                agent.cancel()
                job.done.wait(10)
                return "done"
            except KeyboardInterrupt:
                if approvals.asking:
                    print(dim("  (answer the question above first)"))
                    continue
                outcome = work_menu(job)
                if outcome == "watch":
                    if not job.alive:
                        return "done"
                    status.resume()
                    continue
                if outcome == "stop":
                    job.done.wait(20)
                    return "done"
                approvals.detached = True                     # from now on its questions wait for the user instead of prompting
                status.stop()
                turn["job"] = job
                print(green("  ● left running in the background") + dim("  /status · /fg watch · /tell <instruction> · /stop · or just ask it things"))
                return "detached"

    def run_agent(text: str, typed: Optional[str] = None):
        tr.begin_turn()
        turn["before"] = len(tr.steps)
        if not threaded:                                       # no terminal (scripts, tests): the turn runs right here
            try:
                answer = working(agent.ask, text, on_event=say, verify=True, typed=typed)
                show_turn(answer)
            except (KeyboardInterrupt, Exception) as e:
                show_failure(e)
            return
        status.start()
        agent.progress_callback = on_progress
        job = jobs.start("turn", text[:80], lambda: agent.ask(text, on_event=say, verify=True, typed=typed), agent=agent)
        turn["job"] = job
        if dock.active and os.getenv("ATUN_LIVE_INPUT", "1") != "0":
            # The input box stays usable while it works: what you type is passed to it before its next step, its steps appear as they happen,
            # its questions are asked right here, Ctrl+O shows the details, Ctrl+C twice stops it.
            live["on"], live["queued"] = True, 0
            dock.stop_word = "stop the agent"
            dock.fast_tick = True
            approvals.detached = True                         # its questions wait for the main loop, which asks them inline
            status.stop()                                     # (the spinner would draw over the box: the footer shows "working" instead)
            print(dim("  working: type below, your messages are passed to it before its next step · Ctrl+O shows what it is doing · Ctrl+C twice stops it"))
            return
        if supervise(job) == "done":
            finish_turn(job)

    # ------------------------------------------------------------------ background agents, the troupe and the jobs list
    def parse_bg_args(arg: str) -> tuple[bool, Optional[str], str]:
        """`--fork` and `--name NAME`, in any order, before the task text; returns (fork, name, task)."""
        fork, name, rest = False, None, arg.strip()
        while rest.startswith("--fork") or rest.startswith("--name"):
            if rest.startswith("--fork"):
                fork, rest = True, rest[len("--fork"):].lstrip()
            else:
                name, _, rest = rest[len("--name"):].lstrip().partition(" ")
                name, rest = (name or None), rest.lstrip()
        return fork, name, rest

    def start_background(task: str, fork: bool = False, name: Optional[str] = None) -> None:
        """/bg <task>: another agent works on it in the background; it never asks the user anything, unless named (a troupe member),
        in which case --fork inherits this conversation and its approval questions are parked like any other (/fg answers them)."""
        read_only = sess.plan_only or (sess.mode == "manual" and not name)    # a named member can ask instead of being muted; /plan always wins
        child = Session(root=sess.root, mode=sess.mode, plan_only=read_only, on_event=lambda m: None)
        child.grants = {k: set(v) for k, v in sess.grants.items()}
        child.outside_open = sess.outside_open
        child.approved = set(sess.approved)
        child.scripts_approved = sess.scripts_approved
        if name:                                  # a troupe member can actually get its edits approved, through the same queue as the main turn
            child.confirm, child.confirm_edit = sess.confirm, sess.confirm_edit
            child.ask_user, child.confirm_path = sess.ask_user, sess.confirm_path
            child.allow_mutating = sess.allow_mutating
        sub = ProjectAgent(child, max_steps=agent.max_steps, llm=agent._llm, attach=False)
        if fork:
            sub.history = list(agent.history)     # inherits this conversation verbatim, then diverges: no further context is shared
        job = jobs.start("agent", task[:80], lambda: sub.ask(task, typed=task), agent=sub, name=name)
        who = f"troupe '{job.name}'" if job.name else f"background agent #{job.n}"
        print(green(f"  ● {who} started") + dim(f" (job #{job.n}){' · inherited this conversation' if fork else ''}: {task[:70]}"))
        print(dim("    " + ("read-only (you are in manual mode): it can investigate but not change anything" if read_only
                            else f"it works with this session's permissions ({sess.mode})"
                                 + (" and can ask for approval like any other turn (/fg answers it)" if name
                                    else " and never asks you anything; anything that needs approval is refused"))
                  + f" · /jobs · /job {job.n} · /kill {job.n}" + (f" · /tell {job.name} ..." if job.name else "")))
        if get_settings().provider == "ollama" and not turn.get("shared_said"):
            turn["shared_said"] = True
            print(dim("    note: it shares the local model with this conversation, so both get slower while it runs"))

    def announce(j) -> None:
        j.announced = True
        if j.agent is not None:
            sess.artifacts.update(j.agent.sess.artifacts)
        who = f"troupe '{j.name}'" if j.name else f"background agent #{j.n}"
        if j.error is None:
            text = str(j.result or "").strip()
            print(green(f"  ● {who} finished") + dim(f" ({fmt_duration(j.elapsed())}): {j.title[:60]}  /job {j.n} shows its answer"))
            agent.notes.append(f"Background agent #{j.n}{f' ({j.name})' if j.name else ''} ({j.title[:80]!r}) finished: {text[:700]}")
        else:
            how = "stopped" if isinstance(j.error, KeyboardInterrupt) else f"failed ({type(j.error).__name__}: {str(j.error)[:100]})"
            print(yellow(f"  ● {who} {how}") + dim(f": {j.title[:60]}"))
            agent.notes.append(f"Background agent #{j.n}{f' ({j.name})' if j.name else ''} ({j.title[:80]!r}) {how}.")

    def collect_finished() -> bool:
        """Report what finished while the prompt was free. True when something was printed."""
        did = False
        j = turn["job"]
        if j is not None and not j.alive:
            status.flush()
            finish_turn(j)
            did = True
        for done_job in jobs.unannounced():
            announce(done_job)
            did = True
        waiting = approvals.waiting()
        if waiting and live["on"] and turn["job"] is not None and turn["job"].alive:
            approvals.serve()                                 # the question appears right here, on top of what you were typing (which comes back after)
            turn["waiting_said"] = None
            did = True
        elif waiting and turn["waiting_said"] != waiting:
            turn["waiting_said"] = waiting
            print(yellow(f"  ● the agent is waiting for you: {waiting}") + dim("  /fg to answer it"))
            did = True
        elif not waiting:
            turn["waiting_said"] = None
        return did

    def poll() -> bool:
        j = turn["job"]
        return bool((j is not None and not j.alive) or jobs.unannounced() or (approvals.waiting() and turn["waiting_said"] != approvals.waiting())
                    or (live["on"] and status.has_pending()))

    def busy_text() -> str:
        j = turn["job"]
        if j is not None and j.alive:
            waiting = approvals.waiting()
            if waiting:
                return yellow(f"● waiting for you: {waiting} · /fg")
            now = agent.activity.now_line()
            spin = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(time.time() * 4) % 10]                      # moves while it works, even when no step line is being printed
            pr = status.progress
            streaming = live["text"] + live["think"]
            out_now = pr.tokens_out + int(streaming / 3.5)                                # tokens finished + an estimate of the reply being generated
            rate = ""
            if streaming and live["t0"]:
                rate = f" · ~{int(streaming / 3.5 / max(time.time() - live['t0'], 0.5))} tok/s"
            tok = f" · ↑{fmt_tokens(pr.tokens_in)} ↓{'~' if streaming else ''}{fmt_tokens(out_now)}{rate}" if (pr.tokens_in or out_now) else ""
            state = "thinking" if live["think"] and not live["text"] else "writing" if streaming else "waiting for the model"
            doing = now[:36] if now else f"{working_phrase(time.time())}… ({state})"
            return green(f"● working {spin}") + dim(f" {fmt_duration(j.elapsed())}{tok} · {doing}")
        n = len([x for x in jobs.running() if x.kind == "agent"])
        return green(f"● {n} background agent{'s' if n != 1 else ''}") if n else ""

    def show_jobs() -> None:
        rows = []
        for j in jobs.jobs:
            if j.kind == "turn" and not j.alive and j is not turn["job"]:
                continue                                       # a finished conversation turn is in the conversation already
            mark = {"running": green("●"), "finished": green("✓"), "stopped": yellow("■"), "failed": red("✗")}[j.status()]
            now = ""
            if j.alive and j.agent is not None:
                now = " — " + (j.agent.activity.now_line() or "thinking")[:60]
            kind = "this conversation" if j.kind == "turn" else (f"troupe '{j.name}'" if j.name else "background agent")
            rows.append(f"  {mark} #{j.n} {kind} · {j.status()} {fmt_duration(j.elapsed())} · {j.title[:50]}{now}")
        print("\n".join(rows) if rows else dim("  no jobs. /bg <task> starts a background agent; Ctrl+C while the agent works leaves it running."))

    def show_troupe() -> None:
        """/troupe: the named background agents, addressable later with /tell <name> ...."""
        named = [j for j in jobs.roster() if j.name]
        if not named:
            print(dim("  no troupe members. /bg --fork --name <name> <task> starts one, inheriting this conversation."))
            return
        mark = {"running": green("●"), "finished": green("✓"), "stopped": yellow("■"), "failed": red("✗")}
        for j in named:
            now = " — " + (j.agent.activity.now_line() or "thinking")[:60] if j.alive and j.agent is not None else ""
            print(f"  {mark[j.status()]} '{j.name}' #{j.n} · {j.status()} {fmt_duration(j.elapsed())} · {j.title[:50]}{now}")
        print(dim("  /tell <name> <message> talks to one · /job N its full answer · /jobs every job, named or not"))

    def show_job(n: int) -> None:
        j = jobs.get(n)
        if j is None:
            print(red(f"  no job #{n}: /jobs lists them"))
            return
        named = f" '{j.name}'" if j.name else ""
        print(f"  #{j.n} {j.kind}{named} · {j.status()} · {fmt_duration(j.elapsed())} · {j.title}")
        if j.agent is not None:
            print(dim("  " + j.agent.activity.report(j.agent.sess.todos).replace("\n", "\n  ")))
        if not j.alive:
            if j.error is not None:
                print(red(f"  {type(j.error).__name__}: {str(j.error)[:300]}"))
            elif j.result:
                print("\n" + render_markdown(str(j.result)))

    def stop_everything() -> None:
        for j in jobs.running():
            jobs.kill(j.n)
        approvals.release_all()
        for j in jobs.jobs:
            j.done.wait(5)

    def mode_name() -> str:
        return "plan" if sess.plan_only else sess.mode

    def apply_mode(name: str) -> str:
        """Switch to a permission mode or to plan (read-only); returns the mode actually in force (policy can cap it)."""
        was_plan = sess.plan_only
        if name == "plan":
            agent.set_plan_only(True)
        else:
            if was_plan:
                agent.set_plan_only(False)
            got = sess.set_mode(name)
            if got != name:
                print(yellow(f"  {name} is not allowed by policy; using {got}"))
        if sess.plan_only != was_plan and start_model and llm is None:
            warm["t"] = start_warmup(agent, lambda m: status.write(dim(f"  {m}")))      # plan mode changes the system prompt
        remember_choices()
        return mode_name()

    def show_modes() -> None:
        print("  Modes (current: " + green(mode_name()) + ")")
        for i, m in enumerate(CYCLE, 1):
            mark = green("●") if m == mode_name() else " "
            print(f"   {mark} {i}) {m:<10} {dim(MODE_HELP[m])}")
        print(dim("  Switch: /mode <number|name> · /mode next · Shift+Tab, Alt+M or Alt+Tab cycle (Alt+Tab only where the desktop passes it on)"))

    from atun.ui.welcome import home_short
    dock = Dock(left=lambda: (f"{busy_text()} {dim('·')} " if busy_text() else "") +
                f"{green(mode_name())} {dim('·')} {banner_status(sess, short=True)} {dim('·')} {home_short(sess.root)}",
                right="/help · Shift+Tab mode · Alt+Enter newline · Ctrl+D exit", rule=dim, enabled=None if interactive else False)
    dock.begin()                                          # a real terminal: the input box goes to the bottom; anything else stays inline

    hangup = {"flag": False}

    def on_hangup(signum, _frame):                         # the terminal closed (SIGHUP) or `kill` (SIGTERM): save the work and leave cleanly
        hangup["flag"] = True
        raise Hangup()
    if interactive:
        import signal as _signal
        for _sig in (getattr(_signal, "SIGHUP", None), _signal.SIGTERM):
            if _sig is not None:
                try:
                    _signal.signal(_sig, on_hangup)
                except (ValueError, OSError):
                    pass
    if agent.last_stop not in ("", "done"):                # a resumed session whose last turn never finished
        print(yellow(f"  the last turn did not finish: {STOP_REASONS.get(agent.last_stop, agent.last_stop)}.") + dim("  /continue resumes it"))

    def usage_screen(typed: str, arg: str = "") -> None:
        """Full screen until Ctrl+U; output from a turn that is running waits meanwhile."""
        status.defer = True
        try:
            with status.suspended():
                usage_view.show(arg, live=busy_text)
        finally:
            dock.reframe()
            status.flush()
        if typed:
            prefill(typed)

    def read_line() -> str:
        if not dock.active:
            tag = "plan" if sess.plan_only else sess.mode
            return read_message(f"\n{cyan('atun')}[{tag}]> ")
        status.defer = True                               # background messages wait while the cursor is in the box
        try:
            return dock.read(f"{cyan('❯')} ", read_message, poll=poll)
        finally:
            status.flush()

    while True:
        if hangup["flag"]:
            dock.end()
            if agent.persist:
                save_session(agent)
            return 129
        collect_finished()
        try:
            line = read_line()
        except KeyboardInterrupt:
            if busy() and live["on"]:                         # Ctrl+C (twice, as the box asks) while it works stops the AGENT, not atun
                print(dim("  stopping: what was done so far is kept, /continue resumes it later"))
                agent.cancel()
                approvals.release_all()
                continue
            stop_everything()
            dock.end()
            print()
            if agent.persist:
                save_session(agent)
            return 0
        except EOFError:
            stop_everything()
            dock.end()
            print()
            if agent.persist:
                save_session(agent)
            return 0
        if line.startswith("\x00"):                       # the prompt woke up: a job finished or the agent has a question for you
            prefill(line[1:])
            continue
        if line.startswith(CYCLE_KEY):                    # the mode key was pressed: cycle, and give the typed text back
            typed = line[1:]
            nxt = CYCLE[(CYCLE.index(mode_name()) + 1) % len(CYCLE)]
            if sys.stdout.isatty() and not dock.active:
                print("\033[A\033[2K", end="")                   # erase the line the macro submitted
            print(dim(f"  mode: {apply_mode(nxt)} — {MODE_HELP[mode_name()]}"))
            prefill(typed)
            continue
        if line.startswith(USAGE_KEY):                    # Ctrl+U: the usage screen, then the typed text back
            if sys.stdout.isatty() and not dock.active:
                print("\033[A\033[2K", end="")
            usage_screen(line[1:])
            continue
        if line.startswith(EXPAND_KEY):                   # Ctrl+O: show what the last turn's steps did, and give the typed text back
            typed = line[1:]
            if sys.stdout.isatty() and not dock.active:
                print("\033[A\033[2K", end="")
            show, note = expand_press(tr, bool(busy() and live["on"]))
            if show:
                picked = tr.select("")
                print() if picked else print(dim("  no steps yet"))
                show_steps(picked)
            if note:
                print(dim("  " + note))
            prefill(typed)
            continue
        if not line:
            continue
        if dock.active:
            dock.echo(line)                               # the message stays in the conversation, as the inline prompt did
        if "\n" in line:
            print(dim(f"  (pasted {len(line.splitlines())} lines)"))
        is_question = bool(STATUS_QUESTION.search(line.strip()[:90])) or line.strip().endswith("?")
        if busy() and line.strip() and not line.startswith("/") and not is_question:
            # An instruction while the agent works is steered into the running turn whether or not we're watching
            # it live (`live["on"]`) — that flag is only about whether the streaming view is open, and must never
            # decide whether a typed instruction actually reaches the agent. This used to be gated on live["on"],
            # so anything typed while the agent ran detached (after /bg, or after Ctrl+C -> "left running in the
            # background") fell straight to the side_answer() branch below: it got a conversational-sounding reply
            # but the instruction itself was silently discarded, never delivered to the agent and never carried
            # out — e.g. a detailed multi-sentence request typed while a long turn was running in the background.
            if agent.steer(line.strip()):                     # a message for the agent: kept, and delivered before its next step
                live["queued"] += 1
                print(dim(f"  ↳ queued for the agent (it sees it before its next step; {live['queued']} so far)")
                      if live["on"] else dim(f"  ↳ queued for the agent in the background (it sees it before its next step; {live['queued']} so far)"))
            else:
                print(dim("  (it just finished: send that again as a new message)"))
            continue
        if busy() and line.strip() and not line.startswith("/"):       # phrased as a question = ask about what it is doing, don't steer
            if dock.active:
                dock.echo(line)
            if not turn["told"]:
                turn["told"] = True
                print(dim(f"  (the agent is still working on: {agent.activity.request[:60]!r}: answering from what it has done so far)"))
            print(agent.side_answer(line.strip()))
            print(dim("  (/tell <text> passes an instruction to it · /fg watch it · /stop stop it)"))
            continue
        if busy() and line.startswith("/") and line[1:].split(" ", 1)[0] not in BUSY_OK:
            print(red(f"  the agent is still working: {line.split(' ', 1)[0]} has to wait. Allowed now: ") + dim("/status /tell /stop /fg /bg /jobs /job /kill /steps /out /view /export /help /quota"))
            continue
        if agent.last_stop not in ("", "done") and CONTINUE_WORDS.fullmatch(line.strip()):     # "continue" after a turn that stopped early = /continue
            line = "/continue"
        if not is_command(line, frozenset(agent.userskills.commands)):
            if looks_like_unknown_command(line):
                print(red("unknown command; /help"))
                continue
            run_agent(with_file_hints(line, sess.cwd or sess.root), typed=line)
            continue
        cmd, _, arg = line[1:].partition(" ")
        arg = arg.strip()
        if cmd in ("exit", "quit", "q"):
            stop_everything()
            dock.end()
            return 0
        elif cmd == "help":
            print(HELP)
        elif cmd == "product":
            def run_project_tests() -> tuple:
                tcmd = detect_test_command(sess.root)
                if not tcmd:
                    return 1, "no test command detected: add a test setup (pytest, npm test, go test, ...)"
                res_out = gated_run(sess, tcmd)
                return (exit_code(res_out) if exit_code(res_out) is not None else 1), res_out
            pr = Product(agent, sess, emit=say, run_tests=run_project_tests, syntax=lambda pf: syntax_check(sess, pf))
            psub, _, prest = arg.partition(" ")

            def show_result(res: dict) -> None:
                use = res.get("usage") or {}
                if use.get("calls"):
                    print(dim(f"  cost of this phase: {use['calls']} model calls, {use['input']:,} tokens in / {use['output']:,} out"))
                if res["ok"]:
                    print(green(f"  phase {res['phase']} ({NAMES.get(res['phase'], '')}) complete after {res['rounds']} round(s): every check passes"))
                    print(dim("  review the files (/view docs/product/REQUIREMENTS.md, ARCHITECTURE.md, diagrams/), edit what you want, then /product approve"))
                else:
                    print(red(f"  phase {res['phase']} not finished after {res['rounds']} round(s); still failing:"))
                    for problem in res["problems"][:12]:
                        print(red(f"    - {problem}"))
                    print(dim("  /product next tries again (the model gets this list); you can also fix the files yourself"))
            try:
                if not arg or psub == "status":
                    print(pr.status() if pr.load() or not arg else pr.status())
                    if not arg and not pr.load():
                        print(dim("  /product <idea>   start from an idea: requirements -> architecture -> contracts, each approved by you"))
                elif psub in ("new", "next", "approve", "redo") or pr.load() is None:
                    if psub == "approve":
                        print(green("  " + pr.approve()))
                    elif psub == "redo":
                        pr.redo(prest.strip().upper())
                        print(green(f"  phase {prest.strip().upper()} reset: /product next runs it again"))
                    elif psub == "next":
                        show_result(working(pr.run))
                    else:
                        idea = prest if psub == "new" else arg
                        if not idea.strip():
                            print(red("  describe the product: /product <idea>"))
                        else:
                            pr.start(idea)
                            print(green(f"  product started: {idea.strip()[:100]}"))
                            show_result(working(pr.run))
                else:
                    print(red("  a product already exists here: /product status, /product next, /product approve, or /product new <idea> to start over"))
            except ValueError as e:
                print(red(f"  {e}"))
        elif cmd == "verify":
            if arg in ("off", "fast", "full"):
                os.environ["ATUN_VERIFY"] = arg
            print(f"  verification after code changes: {get_settings().verify}  (/verify off|fast|full)")
        elif cmd == "login":
            from atun.llm.factory import reset_cache
            from atun.llm.setup_provider import run_login
            try:
                run_login(arg.strip(), choose=menu)
            except (EOFError, KeyboardInterrupt, ValueError) as e:
                print(red(f"  {e}" if isinstance(e, ValueError) else "  cancelled"))
            reset_cache()
            print(dim("  /model switches to it"))
        elif cmd == "logout":
            from atun.llm.factory import reset_cache
            from atun.llm.login import logout
            try:
                done = logout(arg.strip() or "claude") if arg.strip() else None
            except ValueError as e:
                print(red(f"  {e}"))
                done = None
            if not arg.strip():
                print(dim("  /logout claude | chatgpt | gemini | deepseek   removes the stored key"))
            elif done is not None:
                print(green(f"  signed out of {arg.strip()}: the key is removed") if done else dim(f"  no stored {arg.strip()} key"))
                reset_cache()
        elif cmd == "skills":
            print(agent.run_skill("list"))
            print(dim("  your skills live in ~/.atun/skills, <repo>/skills and <repo>/.atun/skills · /skill new <name> [user|repo|project] creates one"))
        elif cmd in ("skill", "diagrams"):
            sname, srest = (arg.partition(" ")[0], arg.partition(" ")[2]) if cmd == "skill" else ("diagrams", arg)
            if sname == "new":
                from atun.config import atun_home
                from atun.skill import scaffold
                nm, _, where = srest.strip().partition(" ")
                base = {"user": atun_home() / "skills", "repo": sess.root / "skills", "project": sess.root / ".atun" / "skills"}.get(where.strip() or "project")
                try:
                    made = scaffold(base / nm, nm) if base else []
                    print(green(f"  created {base / nm if base else ''}") + dim("  (SKILL.md = instructions, skill.py = tools, commands/*.md = slash commands)") if made else red("  where: user | repo | project"))
                except (ValueError, FileExistsError) as e:
                    print(red(f"  {e}"))
            elif sname == "reload":
                agent.userskills.load()
                agent._build()
                print(green(f"  reloaded: {len(agent.userskills.skills)} skill(s), {len(agent.userskills.commands)} command(s)"))
            elif sname == "trust":
                ok = agent.userskills.trust(srest.strip())
                if ok:
                    agent._build()
                print(green(f"  trusted and loaded {srest.strip()}") if ok else red(f"  no untrusted skill named {srest.strip()!r} (/skills)"))
            else:
                print(working(agent.run_skill, sname, srest) if sname else agent.run_skill("list"))
        elif cmd == "notes":
            sub, _, rest = arg.partition(" ")
            if sub == "add" and rest.strip():
                print(green(f"  saved as note {sess.notes.add(rest)}"))
            elif sub == "forget" and rest.strip().isdigit():
                print(green("  forgotten") if sess.notes.forget(int(rest)) else red("  no such note"))
            else:
                notes = sess.notes.list()
                for nid, ntext in notes:
                    print(f"  {dim(f'[{nid}]')} {ntext}")
                print(dim("  /notes add <text> · /notes forget <id>  (the agent also saves notes with `remember`)") if notes else
                      dim("  no notes yet: /notes add <text> teaches atun a fact about this project"))
        elif cmd == "tools":
            from atun.tools.registry import DEFERRED
            for tl in agent.tools:
                first = (tl.description or "").strip().splitlines()[0][:96]
                print(f"  {cyan(tl.name):<30} {dim(first)}")
            unloaded = [n for n in DEFERRED if n not in sess.loaded_tools]
            if unloaded:
                print(dim("  available on request (the model loads them with tool_search): " + ", ".join(unloaded)))
        elif cmd == "export":
            from atun.config import state_dir
            from atun.ui.export import to_html, to_markdown
            kind, _, rest = arg.partition(" ")
            as_html = kind.lower() == "html" or arg.lower().endswith((".html", ".htm"))
            name = (rest.strip() if kind.lower() == "html" else arg)
            target = sess.resolve(name, "write") if name else state_dir() / "exports" / f"{agent.session_id}.{'html' if as_html else 'md'}"
            target.parent.mkdir(parents=True, exist_ok=True)
            title = agent.title or "atun session"
            target.write_text(to_html(agent.history, title, str(sess.root)) if as_html else to_markdown(agent.history, title, str(sess.root)))
            print(green(f"  exported to {target}") + (dim("  (open it in a browser: every step is click-to-expand)") if as_html else ""))
        elif cmd in ("out", "expand"):
            picked = tr.select(arg)                       # '' = the last turn, N = one step, A-B = a range, all
            if not picked:
                print(dim("  no steps yet" if not tr.steps else f"  no step matches {arg!r}: /steps lists them, /out 3, /out 3-7, /out all"))
            else:
                show_steps(picked, 250 if len(picked) == 1 else 40)
        elif cmd == "view":
            if not arg:
                print(dim("  /view <file>   shows a file; Markdown is rendered"))
            else:
                try:
                    vf = sess.resolve(arg)
                    if sess.policy.decide("Read", sess.rel(vf), str(vf)) == "deny":
                        print(red("  reading this file is not allowed by a permission rule"))
                    elif vf.suffix.lower() in (".md", ".markdown"):
                        print(render_markdown(vf.read_text(errors="replace")))
                    else:
                        for ln, row in enumerate(vf.read_text(errors="replace").splitlines()[:300], 1):
                            print(f"{dim(f'{ln:>4}')}  {row}")
                except Exception as e:
                    print(red(f"  {e}"))
        elif cmd == "steps":
            listing = tr.listing()
            for sn, sok, shead in listing:
                print(f"  {dim(f'[{sn}]')} {green('✓') if sok else red('✗')} {shead}")
            print(dim("  /out <n> shows the full output of a step") if listing else dim("  no steps yet"))
        elif cmd == "verbose":
            tr.collapsed = not tr.collapsed if not arg else arg.lower() not in ("on", "yes", "1", "true")
            print(f"  tool output: {'collapsed (/out N expands one step)' if tr.collapsed else 'expanded'}")
        elif cmd == "restore":
            saved = sess.guard.saved()
            if not saved:
                print(dim("  no safety copies: nothing with uncommitted changes was touched in this session"))
            elif not arg:
                print("  safety copies of your uncommitted files (taken before the first change):")
                for f in saved:
                    print(f"    {f}")
                print(dim("  /restore <file> brings one back, /restore all brings every one back"))
            else:
                for f in (saved if arg == "all" else [arg]):
                    print((green("  restored ") if sess.guard.restore(f) else red("  no copy of ")) + f)
        elif cmd == "mode":
            choice = arg.strip().lower()
            if choice in ("next", "prev"):
                step = 1 if choice == "next" else -1
                choice = CYCLE[(CYCLE.index(mode_name()) + step) % len(CYCLE)]
            elif choice.isdigit() and 1 <= int(choice) <= len(CYCLE):
                choice = CYCLE[int(choice) - 1]
            if not choice:
                show_modes()
                if interactive:
                    choice = input("  mode number or name (Enter = keep): ").strip().lower()
                    choice = CYCLE[int(choice) - 1] if choice.isdigit() and 1 <= int(choice) <= len(CYCLE) else choice
            if choice in CYCLE:
                print(green(f"  mode: {apply_mode(choice)}") + dim(f" — {MODE_HELP[mode_name()]}"))
            elif choice:
                print(red(f"  unknown mode {choice!r}: {', '.join(CYCLE)}"))
        elif cmd == "plan":
            agent.set_plan_only(arg != "off")
            if start_model and llm is None:
                warm["t"] = start_warmup(agent, lambda m: status.write(dim(f"  {m}")))   # plan mode changes the system prompt
            print(dim("plan mode ON (read-only)" if sess.plan_only else "plan mode OFF"))
        elif cmd == "status":
            if busy() or agent.activity.started:
                print(agent.activity.report(sess.todos))
            s = get_settings()                            # the provider may have changed with /model
            if s.provider == "atun-model":
                from atun.config import saved_state
                print(f"provider=atun-model  server={os.getenv('ATUN_REMOTE_URL') or saved_state('remote_url')}  model={s.model}")
                print(dim("the model runs on your atun server: nothing is loaded on this machine"))
            elif s.provider == "gemini":
                from atun.llm.factory import gemini_models
                print(f"provider=gemini  models={', '.join(gemini_models())}  fallback=local {s.model}")
                print(dim("API model: nothing is loaded locally (the fallback loads only if the API is unavailable)"))
            else:
                try:
                    info = loaded_info(s.ollama_url, s.model)
                except Exception as e:                    # the model server is not running: say so instead of crashing the terminal
                    info = None
                    print(red(f"  the model server at {s.ollama_url} did not answer ({type(e).__name__}): /restart starts it, or `ollama serve`"))
                print(f"provider={s.provider}  model={s.model}")
                print(f"loaded: {info}" if info else "model not loaded in memory (loads on first use)")
            print(f"project={sess.root} mode={sess.mode} test_cmd={detect_test_command(sess.root) or '-'}")
        elif cmd == "cd":
            d = Path(arg).expanduser().resolve()
            if d.is_dir():
                sess.set_root(d)                          # new jail, the new project's settings, fresh shell
                if interactive:
                    _offer_trust(sess)
                    sess.load_remembered()
                agent = ProjectAgent(sess, persist=True, llm=llm)
                if start_model and llm is None:
                    warm["t"] = start_warmup(agent, lambda m: status.write(dim(f"  {m}")))
                print(green(f"project root: {d}"))
            else:
                print(red("not a directory"))
        elif cmd in ("dirs", "jail"):
            if cmd == "jail" and arg:
                os.environ["ATUN_JAIL"] = arg
                sess._close_shell()                       # restart the shell under the new level
            from atun.security.jail import bwrap_available
            print(f"project (jail root): {sess.root}")
            print(f"shell directory    : {sess.cwd}")
            print(f"jail level         : {sess.jail_mode}  (bwrap available: {'yes' if bwrap_available() else 'no'}; policy floor: {sess.policy.jail_min or 'none'})")
            for d in sess.policy.additional_dirs:
                print(f"policy directory   : {d}")
            if sess.outside_open:
                print(yellow("granted            : every folder outside the project, read+write (/revoke outside ends it)"))
            for d, modes in sorted(sess.grants.items()):
                print(f"granted            : {d}  ({'read+write' if 'write' in modes else 'read-only'})")
            print(dim(f"private temp       : {sess.tmpdir}   (the shared /tmp is outside the jail)"))
            if not sess.policy.allow_outside_root:
                print(yellow("policy: leaving the project is not allowed"))
        elif cmd == "allow":
            path, _, kind = arg.partition(" ")
            d = Path(path).expanduser()
            if not path or not d.is_dir():
                print(red("usage: /allow <existing directory> [rw]   (read-only unless rw)"))
            else:
                try:
                    sess.grant(d, {"read", "write"} if kind.strip() == "rw" else {"read"})
                    print(green(f"  {d.resolve()} is now reachable ({'read+write' if kind.strip() == 'rw' else 'read-only'}) for this session"))
                except PermissionError as e:
                    print(red(f"  {e}"))
        elif cmd in ("approvals", "permissions"):
            from atun.security import remembered as store
            sub, _, what = arg.partition(" ")
            if sub == "add" and what.strip():
                what = what.strip()
                key = "" if sess.policy.locked else key_for(what, wide=len(what.split()) == 1)       # one word = the program, more = that command
                if key and remember_key(sess.root, key):
                    sess.approved.add(key)
                    print(green("  remembered for this project: " + (f"every `{key}` command" if len(what.split()) == 1 else key)))
                else:
                    print(red("  not allowed to remember that (interpreters, shells, wrappers, network and cloud tools, scripts, "
                              "dangerous commands, or a locked policy: those always ask)"))
            elif sub == "forget" and what.strip():
                what = what.strip()
                gone = store.forget(sess.root, what)
                if what == "all":
                    sess.approved.clear()
                    sess.outside_open = False
                    for d in list(sess.grants):
                        sess.revoke(Path(d))
                elif what == "outside":
                    sess.outside_open = False
                    sess._close_shell()
                else:
                    sess.approved.discard(what)
                    if Path(what).expanduser().is_dir():
                        sess.revoke(Path(what).expanduser())
                print(dim(f"  forgot {gone} remembered approval(s) (also ended for this session)") if gone else red("  nothing remembered under that name"))
            else:
                data = store.load(sess.root)
                print(f"remembered approvals for {sess.root}" + (yellow("   (ignored: managed policy is locked)") if sess.policy.locked else ""))
                for c in data.commands:
                    print(f"  command  {c}")
                for rd, rmodes in sorted(data.dirs.items()):
                    print(f"  dir      {rd}  ({'read+write' if 'write' in rmodes else 'read-only'})")
                if data.outside:
                    print("  dir      every folder outside the project  (/approvals forget outside)")
                if not data.commands and not data.dirs and not data.outside:
                    print(dim("  none yet: answer [a]lways at a prompt to remember it for this project"))
                print(dim("  this session only: " + (", ".join(sorted(sess.approved - set(data.commands))) or "-")))
                print(dim("  /approvals forget <command prefix | directory | all>"))
        elif cmd == "revoke" and arg == "outside":
            from atun.security import remembered as store
            had = store.forget(sess.root, "outside") or sess.outside_open
            sess.outside_open = False
            sess._close_shell()
            print(dim("  revoked") if had else red("  not granted"))
        elif cmd == "revoke":
            print(dim("  revoked") if arg and sess.revoke(Path(arg).expanduser()) else red("  not granted"))
        elif cmd == "compact":
            try:
                summary = working(agent.compact, arg)
                print(dim(summary) if summary else dim("nothing to compact yet"))
            except Exception as e:
                print(red(f"error: {e}"))
        elif cmd == "rewind":
            if not arg:
                for i, cp in enumerate(agent.checkpoints, 1):
                    print(f"  {i}. {cp.prompt}")
                print(dim("  /rewind <n> returns to before that turn (undoes this session's tracked edits)"))
            elif arg.isdigit():
                print(agent.rewind(int(arg)))
        elif cmd == "sessions":
            for m in list_sessions(sess.root)[:15]:
                print(f"  {m.id}  {m.label()}")
        elif cmd == "resume":
            _resume(agent, sess, arg or "pick")
        elif cmd == "usage":
            usage_screen("", line.partition(" ")[2])
        elif cmd == "cost":
            u = agent.usage
            print(f"model calls: {u['calls']}  tokens in/out: {u['input']}/{u['output']}  "
                  f"tool calls: {agent.total_tool_calls}  recovered text calls: {agent.total_recovered}")
        elif cmd == "model":
            from atun.config import get_api_key
            from atun.llm import catalog
            from atun.llm.factory import reset_cache
            have_key = bool(get_api_key("GEMINI_API_KEY", "GOOGLE_API_KEY"))
            items = catalog.entries(have_key=have_key)
            if not arg:
                print("\n" + cyan("  Where should the model run?"))
                print("\n".join(catalog.render(items, dot=green, dim=dim)))
                print(dim("  ● in use · /model <number or name> · other models: /model claude:<id>  /model gpt:<id>  /model gemini:<model> · keys: /login  /logout"))
                if interactive:
                    pick = input("  model number (Enter = keep current): ").strip()
                    arg = pick
            if arg:
                ent = catalog.find(arg, items)
                had_key = have_key
                if ent is not None and ent.provider == "gemini" and not have_key and (interactive or sys.stdin.isatty()):
                    from atun.llm.setup_provider import run_setup_provider
                    print(dim("  no Gemini key yet: signing in (your browser opens on Google AI Studio; you can also paste the key by hand)"))
                    try:
                        have_key = run_setup_provider("gemini") == 0          # checks the key with Google before it is saved
                    except (EOFError, KeyboardInterrupt, OSError):
                        have_key = False
                if ent is not None and ent.provider in ("gemini", "anthropic", "openai", "deepseek") and sys.stdin.isatty() and (
                        had_key if ent.provider == "gemini" else __import__("atun.llm.login", fromlist=["x"]).has_login(ent.provider)):
                    from atun.llm.login import LABELS
                    from atun.llm.setup_provider import run_setup_provider
                    try:
                        again = input(f"  {LABELS[ent.provider]}: signed in. Enter = use it, l = sign in again (opens your browser): ").strip().lower() in ("l", "login", "sign in")
                    except (EOFError, KeyboardInterrupt):
                        again = False
                    if again:
                        try:
                            run_setup_provider(ent.provider, force_ask=True)            # replaces the stored key only after the new one is checked
                        except (EOFError, KeyboardInterrupt, OSError):
                            print(dim("  cancelled: the stored key is kept"))
                if ent is None:
                    print(red(f"  no model matches {arg!r}; /model lists them"))
                elif ent.kind == "atun":
                    from atun.config import saved_state
                    from atun.llm.setup_provider import run_setup_atun
                    print(dim("  " + catalog.explain(ent)))
                    try:
                        ok_login = run_setup_atun() == 0           # asks for the address and token when missing; else re-checks the saved login on the server
                    except (EOFError, KeyboardInterrupt):
                        ok_login = False
                    if not ok_login:
                        print(red("  the Atun model is not usable (see above): nothing changed"))
                    else:
                        was_local = get_settings().provider == "ollama"
                        name = saved_state("remote_model") or saved_state("model")
                        os.environ["ATUN_PROVIDER"] = "atun-model"
                        os.environ["ATUN_MODEL"] = name
                        save_state(provider="atun-model", model=name)
                        reset_cache()
                        print(green(f"  ✓ now using {name} on your atun server"))
                        if was_local and start_model and llm is None:
                            if warm["t"] is not None and warm["t"].is_alive():
                                warm["t"].join(timeout=120)
                            catalog.release_local(lambda m: print(dim(f"  {m}")))        # the local model no longer needs the GPU
                elif ent.provider in ("anthropic", "openai", "deepseek"):
                    from atun.config import cloud_model_key, saved_state
                    from atun.llm.factory import is_openai_cloud
                    from atun.llm.login import has_login
                    from atun.llm.setup_provider import run_setup_provider
                    needs_key = not has_login(ent.provider) and (ent.provider != "openai" or is_openai_cloud())
                    ok_key = True
                    if needs_key:
                        print(dim(f"  not signed in to {ent.where.replace(' API', '')} yet: signing in (your browser opens; nothing is saved until it is checked)"))
                        try:
                            ok_key = run_setup_provider(ent.provider) == 0
                        except (EOFError, KeyboardInterrupt):
                            ok_key = False
                    if not ok_key:
                        print(red("  not changed: run `atun setup-provider " + ("claude" if ent.provider == "anthropic" else ent.provider) + "` to set the key"))
                    else:
                        print(dim("  " + catalog.explain(ent)))
                        was_local = get_settings().provider == "ollama"
                        chosen = (saved_state(cloud_model_key(ent.provider)) or ent.name) if needs_key else ent.name      # just signed in: the model the sign-in picked (your plan may not have the row's default)
                        os.environ["ATUN_PROVIDER"] = ent.provider
                        os.environ.pop("ATUN_MODEL", None)              # this provider's own saved model decides; a leftover local name must never reach the API
                        save_state(**{"provider": ent.provider, cloud_model_key(ent.provider): chosen})
                        reset_cache()
                        print(green(f"  ✓ now using {chosen} on {ent.where}") + dim("   /model local comes back to your machine"))
                        if was_local and start_model and llm is None:
                            if warm["t"] is not None and warm["t"].is_alive():
                                warm["t"].join(timeout=120)
                            catalog.release_local(lambda m: print(dim(f"  {m}")))        # the local model no longer needs the GPU
                elif ent.where != "local" and not have_key:
                    print(red("  no Gemini key: run `atun login gemini` (opens your browser) or `atun setup-provider gemini` first"))
                else:
                    print(dim("  " + catalog.explain(ent)))
                    if ent.where == "local":
                        name = ent.name
                        os.environ["ATUN_PROVIDER"] = "ollama"
                        os.environ.pop("ATUN_MODEL", None)                  # a model name set by an earlier switch (Atun server, Claude...) is not this one
                        save_state(provider="ollama", model=name)
                        reset_cache()
                        if start_model and llm is None:
                            was = name in [n.split(":latest")[0] for n in loaded_info_names()]
                            ok = catalog.activate_local(name, lambda m: print(dim(f"  {m}")))
                            print(green(f"  ✓ {name} " + ("was already loaded: reusing it" if was else "loaded")) if ok else red("  could not load it"))
                            warm["t"] = start_warmup(agent, lambda m: status.write(dim(f"  {m}")))
                    else:
                        was_local = get_settings().provider == "ollama"
                        os.environ["ATUN_PROVIDER"] = "gemini"
                        if ent.key == "gemini":
                            os.environ.pop("ATUN_GEMINI_MODELS", None)
                            save_state(provider="gemini", gemini_models="")
                        else:
                            os.environ["ATUN_GEMINI_MODELS"] = ent.name
                            save_state(provider="gemini", gemini_models=ent.name)
                        reset_cache()
                        print(green(f"  ✓ now using {ent.name}") + dim("   signed in: the key is stored owner-only in ~/.config/atun/keys.env; /login gemini replaces it, /logout gemini removes it"))
                        if was_local and start_model and llm is None:
                            if warm["t"] is not None and warm["t"].is_alive():
                                warm["t"].join(timeout=120)               # never unload under a running warm-up (it fails with ResponseError)
                            catalog.release_local(lambda m: print(dim(f"  {m}")))
            s = get_settings()
            remember_choices()
            from atun.llm.factory import gemini_models
            print(f"provider: {s.provider}   " + (f"pool: {', '.join(gemini_models())}  (fallback: local {s.model})"
                                                 if s.provider == "gemini" else f"model: {s.model}"))
            if s.provider in ("anthropic", "openai", "deepseek"):
                print(dim("  billed to your account · /model lists Claude, ChatGPT, DeepSeek, Gemini, your atun server and local models"))
        elif cmd == "think":
            from atun.llm.deepseek import THINK_LEVELS, think_level
            from atun.llm.factory import reset_cache
            s = get_settings()
            level = arg.lower()
            if s.provider != "deepseek":
                print(dim("  /think applies to DeepSeek: pick it with /model deepseek"))
            elif level and level not in THINK_LEVELS:
                print(red("  usage: /think " + "|".join(THINK_LEVELS)))
            else:
                if level:
                    os.environ["ATUN_DEEPSEEK_THINK"] = level
                    save_state(deepseek_think=level)
                    reset_cache()
                print(f"  {s.model} · thinking: {think_level(s.think)}")
        elif cmd == "quota":
            from atun.llm.factory import get_llm
            try:
                llm = get_llm("quota")
            except Exception as e:
                print(red(f"  {e}"))
                continue
            rows = llm.quota_report() if hasattr(llm, "quota_report") else []
            if not rows:
                print(dim("  local model: no quota"))
            for r in rows:
                if r["limits"]:
                    lim = r["limits"]
                    print(f"  {r['model']:<26} {r['requests']:>4}/{lim['rpd']} requests today ({r['left']} left)   "
                          f"{r['tokens_in']:,} in / {r['tokens_out']:,} out tokens   limits {lim['rpm']}/min {lim['tpm']:,} tok/min")
                else:
                    print(dim(f"  {r['model']:<26} fallback, unlimited"))
        elif cmd == "bg":
            if arg:
                fork, bg_name, task = parse_bg_args(arg)
                if task:
                    start_background(task, fork=fork, name=bg_name)
                else:
                    print(red("  /bg --fork --name <name> <task>   the task text is missing"))
            else:
                print(dim("  /bg <task>   start a background agent (its own conversation; it never asks you anything)"))
                print(dim("  /bg --fork --name <name> <task>   a named troupe member: inherits this conversation, can ask for approval, /tell <name> ... later"))
                print(dim("  Ctrl+C while the agent works keeps it running; then /bg leaves it in the background and frees the prompt"))
        elif cmd == "troupe":
            show_troupe()
        elif cmd == "jobs":
            show_jobs()
        elif cmd == "job":
            show_job(int(arg) if arg.isdigit() else (turn["job"].n if turn["job"] is not None else 0))
        elif cmd == "kill":
            job_n = int(arg) if arg.isdigit() else 0
            print(dim(f"  stopping #{job_n}") if jobs.kill(job_n) else red(f"  no running job #{arg or '?'}: /jobs lists them"))
        elif cmd == "tell":
            tell_name, _, rest = arg.partition(" ")
            member = jobs.by_name(tell_name) if tell_name else None
            if member is not None and member.agent is not None and not rest:
                print(dim(f"  /tell {tell_name} <message>   the message is missing"))
            elif member is not None and member.agent is not None and member.alive:
                member.agent.steer(rest)                  # the same "it sees this before its next step" queuing /tell gives the main turn
                print(dim(f"  → sent to '{member.name}': it sees this before its next step"))
            elif member is not None and member.agent is not None:                      # finished: resume it with what it already knows
                resumed, resumed_msg = member.agent, rest
                jobs.start("agent", rest[:80], lambda resumed=resumed, resumed_msg=resumed_msg: resumed.ask(resumed_msg, typed=resumed_msg), agent=member.agent, name=member.name)
                print(dim(f"  → '{member.name}' is back on it (it keeps what it already knows) · /job to see the new answer"))
            else:
                print(dim("  → sent: it sees this before its next step") if arg and agent.steer(arg) else dim("  nothing is running, or nothing to tell: /tell <instruction> · /tell <troupe-name> <message>"))
        elif cmd == "stop":
            print(dim("  stopping: what was done is kept, /continue resumes it") if agent.cancel() else dim("  nothing is running"))
        elif cmd == "fg":
            j = turn["job"]
            if (j is None or not j.alive) and approvals.waiting():       # a troupe member is parked, with no main turn to /fg back into
                approvals.serve()
                turn["waiting_said"] = None
            elif j is None or not j.alive:
                print(dim("  nothing is running in the background" + ("" if not jobs.running() else ": /job N shows a background agent")))
            else:
                print(dim("  watching it again (Ctrl+C asks it things, leaves it, or stops it)"))
                status.resume()
                agent.progress_callback = on_progress
                if supervise(j) == "done":
                    finish_turn(j)
        elif cmd == "reset":
            agent.reset()
            agent.last_stop = ""
            print(dim("conversation cleared"))
        elif cmd == "continue":
            if agent.last_stop in ("", "done") and not arg:
                print(dim("  nothing to continue: the last turn finished. Say what you want next, or /continue <instruction> to push on anyway."))
            else:
                if sess.todos:                                   # show where the work stands before it carries on
                    session_event(todo_view(sess.todos))
                run_agent(agent.resume_prompt(arg), typed=arg or None)
        elif cmd == "restart":
            # the runtime starts over, the conversation stays: a fresh shell, fresh model clients, skills and tools re-read, the model server checked
            from atun.llm.factory import reset_cache as reset_llm
            sess._close_shell()
            reset_llm()
            agent.userskills.refresh()
            agent._build()
            if start_model and llm is None:
                if ensure_ready(lambda m: print(dim(f"  {m}")), None):
                    warm["t"] = start_warmup(agent, lambda m: status.write(dim(f"  {m}")))
            sess.approved.clear()
            sess.load_remembered()
            print(green("  restarted: shell, model connection, tools and skills are fresh; the conversation and your files are untouched") +
                  (dim(f"  ({agent.last_stop} turn can be resumed with /continue)") if agent.last_stop not in ("", "done") else ""))
        elif cmd == "test":
            rt = next(x for x in make_tools(sess) if x.name == "run_tests")
            out = rt.invoke({"command": arg})
            print(out)
            code = exit_code(out)
            if code not in (None, 0, 126, 127):             # the tests ran and failed: the agent fixes the cause now, as it does at the end of a turn
                print(yellow("  tests failed: the agent is fixing it") + dim("  (Ctrl+C stops it)"))
                run_agent("The tests failed. Find the cause from this output and fix the CODE (change a test only if the test itself is wrong), "
                          "then run the tests again until they pass:\n" + out[-3500:])
        elif cmd == "fix":
            fbase = project_dir(sess.cwd or sess.root) or sess.root
            c = arg or with_cd(sess, fbase, detect_test_command(fbase))
            if not c:
                run_agent("Find out how to build/test this project, run it, and fix any failures.")
                continue
            try:
                r = working(agent.fix_loop, c, on_event=say)
            except KeyboardInterrupt:
                print(red("\n  interrupted"))
                continue
            print((green("✔ passing") if r["success"] else red(f"✘ not fixed: {r.get('reason')}")) +
                  f" after {r['iterations']} run(s)")
            if not r["success"]:
                print(dim((r.get("output") or "")[-1200:]))
        elif cmd == "undo":
            print(sess.undo())
        elif cmd == "diff":
            files = sorted({e[0] for e in sess.edits})
            print("\n".join(files) if files else dim("no edits this session"))
        elif cmd == "todo":
            print(render_todos(sess.todos) or dim("no tasks"))
        elif cmd == "ps":
            rows = sess.procs.status()
            print("\n".join(f"{r['name']}: pid {r['pid']} {'running' if r['running'] else 'exited ' + str(r['exit'])} "
                             f"up {r['uptime_s']}s  {r['command']}" for r in rows) or dim("no background processes"))
        elif cmd == "logs":
            name, _, n = arg.partition(" ")
            try:
                print(sess.procs.tail(name or next(iter(sess.procs.procs), ""), int(n) if n.isdigit() else 40))
            except KeyError as e:
                print(red(str(e)))
        elif cmd == "stop":
            if arg in ("", "all"):
                sess.procs.stop_all()
                print(dim("all background processes stopped"))
            else:
                try:
                    print(sess.procs.stop(arg))
                except KeyError as e:
                    print(red(str(e)))
        elif cmd == "build":
            if not arg:
                print(red("usage: /build <what to build>"))
                continue
            if sess.plan_only:
                print(red("plan mode is on (/plan off first)"))
                continue
            try:
                todos = working(agent.plan_build, arg, on_event=say)
                if not todos:
                    print(red("the model produced no task list; try rephrasing, or use a larger model"))
                    continue
                print("\n" + render_todos(todos))
                if input(f"\nBuild these {len(todos)} tasks now? [Y/n] ").strip().lower() in ("n", "no"):
                    continue
                r = working(agent.run_build, arg, on_event=say)
            except KeyboardInterrupt:
                sess.procs.stop_all()
                print(red("\n  interrupted"))
                continue
            print((green("✔ build complete") if r["success"] else red(f"✘ stopped at: {r.get('failed')} ({r.get('reason')})")) +
                  f"  {r['completed']}/{r['total']} tasks")
        elif cmd == "script":
            if not arg:
                print(red("usage: /script <task>   (language: /lang)"))
                continue
            try:
                res = run_task(arg, lang, attempts, base_code=code, on_event=say)
            except Exception as e:
                print(red(f"error: {e}"))
                continue
            code = res["code"] or code
            print(code)
            print((green("✔ passed") if res["success"] else red("✘ still failing")) +
                  f" after {res['attempts']} attempt(s) {dim(res['run_dir'])}")
            if not res["success"]:
                print(dim(res["last_result"] or ""))
        elif cmd == "lang":
            try:
                lang, code = get_lang(arg).name, ""
                if not get_lang(lang).available:
                    print(red(f"warning: {get_lang(lang).tool} not installed"))
            except ValueError as e:
                print(red(str(e)))
        elif cmd == "langs":
            print("installed:", ", ".join(available()))
            print("missing:  ", ", ".join(n for n in LANGS if n not in available()) or "-")
        elif cmd == "show":
            print(code or dim("(no script yet)"))
        elif cmd == "save" and arg:
            Path(arg).expanduser().write_text(code)
            print(green(f"saved {arg}"))
        elif cmd == "load" and arg:
            p = Path(arg).expanduser()
            if p.is_file():
                f = by_extension(p.name)
                lang = f.name if f else lang
                code = p.read_text()
                print(green(f"loaded {p} as {lang}"))
            else:
                print(red("file not found"))
        elif cmd == "run":
            src = Path(arg).expanduser().read_text() if arg else code
            if not src:
                print(dim("(nothing to run)"))
                continue
            r = run_code(src, lang)
            print(r["stdout"], end="")
            print(red(r["stderr"]) if r["stderr"] else "", end="")
            print(dim(f"[exit {r['exit_code']}]"))
        else:
            if cmd in agent.userskills.commands:
                skill_name, _desc, template = agent.userskills.commands[cmd]
                run_agent(template.replace("$ARGUMENTS", arg).strip(), typed=arg)   # the template is a file's text: only the arguments were typed
            else:
                print(red("unknown command; /help"))
