"""run_code: write and run a throwaway script in any supported language (compiled ones are built first).

Scripts run through the same permission gate, jail and persistent shell as every other command. Unsaved scripts live in the
session's private temp directory and are deleted right after the run; `save_as` keeps one in <project>/.atun/scripts/<name>/
(written like any other edit: diff, confirmation, undo)."""
import re
import shlex
import shutil
import uuid
from pathlib import Path

from langchain_core.tools import tool

from atun.code.languages import EXE as _EXE
from atun.code.languages import LANGS, expand, get_lang
from atun.runtime import deps
from atun.runtime.session import Session
from atun.tools.files import apply_write
from atun.tools.shell import gated_run


def build_command(lang, rundir: Path, cwd: Path, args: str, has_stdin: bool, env_file: str = "", pythonpath: str = "") -> str:
    """Build (in the scratch dir, if the language needs it) then run FROM `cwd`, so files the script writes land where the
    user is working. Both parts are subshells: the session's own working directory is never changed."""
    src, binpath = str(rundir / lang.src_name), str(rundir / f"main{_EXE}")
    run = expand(lang.run, src, binpath)
    if lang.name == "python":
        run[0] = "python3"                      # the user's python (with their libraries), not atun's own venv
    if lang.name == "java":
        run = ["java", "-cp", str(rundir), "Main"]
    run_cmd = shlex.join(run) + (f" {args}" if args.strip() else "") + (f" < {shlex.quote(str(rundir / 'stdin.txt'))}" if has_stdin else "")
    prefix = ""
    if env_file:                                # model access for the script: the token lives in a private file
        prefix = f". {shlex.quote(env_file)} && " + (
            f"export PYTHONPATH={shlex.quote(pythonpath)}${{PYTHONPATH:+:$PYTHONPATH}} && " if pythonpath else "")
    parts = []
    if lang.build:
        parts.append(f"(cd {shlex.quote(str(rundir))} && {shlex.join(expand(lang.build, lang.src_name, binpath))})")
    parts.append(f"(cd {shlex.quote(str(cwd))} && {prefix}{run_cmd})")
    return " && ".join(parts)


def make_script_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def run_code(language: str, code: str, arguments: str = "", stdin: str = "", save_as: str = "") -> str:
        """Write and run a script now (python perl bash c cpp go rust java javascript ruby php); compiled ones are built first. Use it to compute, process or CREATE data. Scripts can call the model: python `from atun_llm import ask, ask_json`; other languages curl $ATUN_LLM_URL/ask. save_as=name keeps it in .atun/scripts/name/."""
        try:
            lang = get_lang(language)
        except ValueError as e:
            return f"error: {e}"
        if not lang.available:
            return f"error: {lang.name} is not installed here ({lang.tool} not found). Supported and installed: " + \
                   ", ".join(n for n, l in LANGS.items() if l.available)
        from atun.security.permissions import METADATA_RX, deny_reason
        if METADATA_RX.search(code):
            return "DENIED: this script reaches a cloud metadata address (a machine's own credentials). Scripts may not do that."
        why = deny_reason(code)                 # the hard deny-list (sudo, mkfs, rm -rf /, ...) must see the script's own body,
        if why is not None:                     # not just the `bash <scriptfile>` wrapper that runs it
            return f"DENIED: {why}"
        keep = re.sub(r"[^A-Za-z0-9_.-]", "-", save_as.strip())[:60]
        if keep:
            rundir = sess.root / ".atun" / "scripts" / keep
            msg = apply_write(sess, f".atun/scripts/{keep}/{lang.src_name}", None, code)
            if not msg.startswith("edited"):
                return msg                      # declined, denied or protected: nothing runs
            note = f"[saved .atun/scripts/{keep}/{lang.src_name}]\n"
        else:
            rundir = sess.tmpdir / "scripts" / uuid.uuid4().hex[:8]
            rundir.mkdir(parents=True, exist_ok=True)
            (rundir / lang.src_name).write_text(code)
            note = ""
        if stdin:
            (rundir / "stdin.txt").write_text(stdin)
        env_file, pypath = "", ""
        if "atun_llm" in code or "ATUN_LLM" in code:
            bridge = sess.llm_bridge()
            if bridge is None:
                return "error: no model is attached to this session, so a script cannot call it"
            bridge.reset()
            env_file, pypath = str(sess.tmpdir / "llm-env.sh"), str(sess.tmpdir)
        try:
            def run() -> str:
                shown, total = 40, len(code.splitlines())
                preview = "\n".join("      | " + ln[:110] for ln in code.splitlines()[:shown])
                if total > shown:                                                    # the person approves what they can see: say how much they do NOT see, and where all of it is
                    preview += f"\n      | ... {total - shown} more lines not shown ({len(code):,} characters in all): the whole script is {rundir / lang.src_name}"
                return gated_run(sess, build_command(lang, rundir, sess.cwd or sess.root, arguments, bool(stdin), env_file, pypath),
                                 label=f"$ run {lang.name} script ({len(code.splitlines())} lines)", context_root=rundir,
                                 why=f"runs a {lang.name} script the model wrote, from your project folder:\n{preview}")
            out = run()
            installed: list = []
            while lang.name == "python" and len(installed) < 3:               # a missing library is not a dead end: install it, run again
                mod = deps.module_from_error(out)
                if not mod or mod in installed or not deps.ensure_module(sess, mod):
                    break
                installed.append(mod)
                out = run()
            if installed:
                out = f"[installed {', '.join(deps.MODULE_TO_PKG.get(m, m) for m in installed)} automatically and ran the script again]\n" + out
            elif lang.name == "python" and deps.module_from_error(out):
                mod = deps.module_from_error(out)
                out += (f"\n[the library '{mod}' is not installed and was not installed automatically: install it with "
                        f"`{deps.sys.executable} -m pip install {deps.MODULE_TO_PKG.get(mod or '', mod)}` (or run `atun setup`), then run the script again]")
        finally:
            if not keep:
                shutil.rmtree(rundir, ignore_errors=True)
        return note + out

    @tool
    @hooked
    def ask_model(prompt: str, as_json: bool = False, system: str = "") -> str:
        """Ask the model itself a focused question with NO tools: generate or transform data, classify, extract, summarize, write realistic test content. as_json=true returns validated JSON. Use it for fuzzy work instead of writing long text yourself."""
        if sess.model_call is None:
            return "error: no model is attached to this session"
        try:
            return sess.model_call(prompt, system, as_json, 1500)
        except Exception as e:
            return f"error: the model call failed: {type(e).__name__}: {str(e)[:300]}"

    return [run_code, ask_model]
