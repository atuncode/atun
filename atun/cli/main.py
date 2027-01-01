import argparse
import sys
from pathlib import Path

from atun.core.script import run_code, run_task


def main(argv=None):
    p = argparse.ArgumentParser(prog="atun", description="Atun: local agentic coding terminal")
    p.add_argument("-C", "--dir", default=None, help="project directory (default: current; you are asked to confirm)")
    p.add_argument("-c", "--continue", dest="continue_last", action="store_true",
                   help="continue the most recent session in this directory")
    p.add_argument("-r", "--resume", nargs="?", const="pick", default=None, metavar="ID",
                   help="resume a saved session (omit ID to pick from a list)")
    p.add_argument("--add-dir", action="append", default=[], metavar="PATH",
                   help="let the agent read and write this directory besides the project (repeatable)")
    p.add_argument("--jail", choices=["off", "paths", "bwrap"], default=None,
                   help="filesystem jail: off, paths (ask before leaving the project; default), bwrap (kernel sandbox)")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask to confirm the directory")
    p.add_argument("--mode", choices=["manual", "auto-edit", "auto"], default=None,
                   help="permission mode (skips the menu); manual = ask before edits and risky commands")
    p.add_argument("--model", default=None, help="Ollama model to use (skips the model menu)")
    p.add_argument("--auto", action="store_true", help="shortcut for --mode auto")
    p.add_argument("--plan", action="store_true", help="start in read-only plan mode")
    p.add_argument("--no-start", action="store_true", help="don't start/preload the model")
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="one-shot: plan, write, execute and debug a single-file program")
    r.add_argument("task")
    r.add_argument("-l", "--lang", default="python", help="python perl bash c cpp go rust java javascript ruby php")
    r.add_argument("-n", "--attempts", type=int, default=None)
    r.add_argument("--stdin", default="")

    x = sub.add_parser("exec", help="run a code file in the sandbox")
    x.add_argument("file")
    x.add_argument("-l", "--lang", default=None)

    a_ = sub.add_parser("ask", help="one-shot agent question on the project (read-only unless --mode auto)")
    a_.add_argument("question")

    d = sub.add_parser("doctor", help="check the model runtime, toolchains, documents/images tools, cloud CLIs, policy")
    d.add_argument("--no-model", action="store_true", help="skip the model/GPU checks")
    d.add_argument("--plain", action="store_true", help="no colors")
    d.add_argument("--fix", action="store_true", help="then install what is missing (same as `atun setup`)")

    mo = sub.add_parser("modernize", help="bring old code up to current idioms with the linters' own safe fixes (preview first; --apply writes and runs the tests)")
    mo.add_argument("path", nargs="?", default=".")
    mo.add_argument("--apply", action="store_true", help="write the safe fixes, then run the project's tests")

    ev = sub.add_parser("eval", help="score the configured model on the built-in coding tasks")
    ev.add_argument("--runs", type=int, default=1, help="runs per task (models are non-deterministic; use >=3)")
    ev.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    ev.add_argument("--list", action="store_true", help="list tasks and exit")

    sp = sub.add_parser("setup-provider", help="store and check the API key for a provider: gemini, claude, openai (ChatGPT), deepseek, or atun-model (your own server)")
    sp.add_argument("provider", nargs="?", default="gemini", help="gemini | claude (anthropic) | openai (chatgpt) | deepseek | atun-model; local Ollama needs no setup")
    sp.add_argument("--url", default="", help="atun-model: the server address, e.g. https://atun.example.com (the token is asked hidden, or read from ATUN_REMOTE_TOKEN)")
    sp.add_argument("--logout", action="store_true", help="atun-model: forget the saved server address and token on this machine")
    lg = sub.add_parser("login", help="sign in to Claude, ChatGPT, Gemini or DeepSeek: opens the provider's key page in your browser, then takes the key from the clipboard or a paste (checked before it is saved)")
    lg.add_argument("provider", nargs="?", default="", help="claude | chatgpt (openai) | gemini | deepseek; omit to pick from a list")
    lo = sub.add_parser("logout", help="remove the stored API key of a provider")
    lo.add_argument("provider", help="claude | chatgpt (openai) | gemini | deepseek")
    sm = sub.add_parser("setup-model", help="get the model ready: pull it if missing, make it issue real tool calls (creates a derived Ollama model if needed)")
    sm.add_argument("--pull", action="store_true", help="download the model when it is not installed")

    st = sub.add_parser("setup", help="install what the agent needs: Python libraries, Chromium, pandoc, git, ... (asks first)")
    st.add_argument("--yes", "-y", action="store_true", help="do not ask")
    st.add_argument("--all", action="store_true", help="also the optional tools (LibreOffice, graphviz, OCR, ImageMagick, ...)")
    st.add_argument("--check", action="store_true", help="only list what is missing")
    sv = sub.add_parser("serve", help="start the MCP server (stdio; --http for the authenticated network server)")
    sv.add_argument("--http", action="store_true", help="serve over HTTP with bearer-token auth (needs a token: atun token create)")
    sv.add_argument("--host", default="127.0.0.1", help="bind address for --http (default: this machine only; the Docker image uses 0.0.0.0 behind a proxy)")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--docker", action="store_true", help="start the dockerized server stack (Ollama + API) from server/ instead of running here")
    sv.add_argument("-d", "--detach", action="store_true", help="with --docker: run in the background (logs: atun server logs -f)")
    sv.add_argument("--no-gpu", action="store_true", help="with --docker: no NVIDIA GPU (tests, laptops)")
    ds = sub.add_parser("server", help="manage the dockerized server: up, down, restart, status, logs, token, config, check, update, pull-model, build")
    ds.add_argument("action", choices=["up", "down", "restart", "status", "logs", "token", "pull-model", "build", "check", "update", "config"])
    ds.add_argument("rest", nargs="*", help="for `token`: create NAME --scope read | list | revoke NAME;  for logs/restart: a service (atun, ollama)")
    ds.add_argument("-d", "--detach", action="store_true", help="up: run in the background")
    ds.add_argument("-f", "--follow", action="store_true", help="logs: keep following")
    ds.add_argument("--tail", type=int, default=100, help="logs: last N lines")
    ds.add_argument("--build", action="store_true", help="up: rebuild the API image first")
    ds.add_argument("--no-gpu", action="store_true", help="no NVIDIA GPU (tests, laptops)")
    ds.add_argument("--scope", action="append", default=[], choices=["read", "exec", "model"], help="token create: read = ask about projects; exec = edit files and run code; model = use the server's model from another atun")
    ds.add_argument("--days", type=int, default=None, help="token create: valid for N days (default 90)")
    ds.add_argument("--no-check", action="store_true", help="up: skip the preflight check (Docker, GPU runtime, disk, port)")
    ds.add_argument("-v", "--verbose", action="store_true", help="print the docker compose command that runs")
    tk = sub.add_parser("token", help="API tokens for the network server: create (shown once), list, revoke")
    tk.add_argument("action", choices=["create", "list", "revoke"])
    tk.add_argument("name", nargs="?", default="")
    tk.add_argument("--scope", action="append", default=[], choices=["read", "exec", "model"], help="read = ask about projects (plan mode); exec = edit files and run code; model = use the server's model from another atun")
    tk.add_argument("--days", type=int, default=90, help="valid for N days (0 = never expires; not recommended)")
    m = sub.add_parser("mcp", help="MCP servers atun can use: list, add, remove, trust (Gmail, GitHub, Calendar, ...)")
    m.add_argument("action", choices=["list", "add", "remove", "trust"])
    m.add_argument("name", nargs="?", default="")
    m.add_argument("--url", default="", help="a remote server (https)")
    m.add_argument("--env", action="append", default=[], metavar="NAME[=value]", help="environment for the server (NAME alone passes your ${NAME})")
    m.add_argument("command", nargs="*", help="after --: the program that starts the server")
    a = p.parse_args(argv)

    if a.jail:
        import os
        os.environ["ATUN_JAIL"] = a.jail
    if a.cmd is None:  # no subcommand -> interactive terminal
        from atun.ui.repl import repl
        return repl(Path(a.dir) if a.dir else None, "auto" if a.auto else a.mode, a.plan, not a.no_start,
                    confirm_dir=not a.yes, model=a.model, continue_last=a.continue_last, resume=a.resume,
                    add_dirs=a.add_dir)
    if a.cmd == "eval":
        from atun.cli.evalcmd import run_eval
        return run_eval(a.runs, [x for x in a.tasks.split(",") if x], a.list, a.model)
    if a.cmd == "setup-provider":
        from atun.cli.setup_provider import run_setup_provider
        if a.logout:
            from atun.llm.setup_provider import logout_atun
            return logout_atun()
        return run_setup_provider(a.provider, url=a.url or None)
    if a.cmd == "login":
        from atun.llm.setup_provider import run_login
        try:
            return run_login(a.provider)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    if a.cmd == "logout":
        from atun.llm.login import logout
        try:
            done = logout(a.provider)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print("signed out: the key is removed" if done else f"no stored {a.provider} key")
        return 0 if done else 1
    if a.cmd == "setup-model":
        from atun.cli.setup_model import run_setup_model
        return run_setup_model(a.model, pull=getattr(a, "pull", False))
    if a.cmd == "setup":
        from atun.cli.setup_deps import run_setup
        return run_setup(yes=a.yes, include_optional=a.all, check_only=a.check)
    if a.cmd == "modernize":
        from atun.cli.modernize import run_modernize
        return run_modernize(a.path, apply=a.apply)
    if a.cmd == "doctor":
        from atun.cli.doctor import exit_code as doctor_exit
        from atun.cli.doctor import render, run_checks
        rows = run_checks(Path(a.dir or "."), model=not a.no_model)
        print(render(rows, color=sys.stdout.isatty() and not a.plain))
        if a.fix:
            from atun.cli.setup_deps import run_setup
            print()
            run_setup(yes=False)
        return doctor_exit(rows)
    if a.cmd == "mcp":
        from atun.cli.mcpcmd import run as mcp_run
        return mcp_run(a.action, a.name, a.command, a.url, a.env, root=Path(a.dir).expanduser() if a.dir else None)
    if a.cmd == "token":
        from atun.server import tokens
        if a.action == "list":
            import datetime
            toks = tokens.listing()
            for n, sc, until in toks:
                print(f"{n}  scopes={','.join(sc)}  " + ("never expires" if not until else "expires " + datetime.datetime.fromtimestamp(until).strftime("%Y-%m-%d")))
            print("" if toks else "no tokens")
            return 0
        if a.action == "revoke":
            ok = tokens.revoke(a.name)
            print("revoked" if ok else f"no token named {a.name!r}")
            return 0 if ok else 1
        try:
            tok = tokens.create(a.name, a.scope or ["model", "read"], a.days or None)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"Token for {a.name!r} (scopes: {','.join(a.scope or ['model', 'read'])}). It is shown ONCE; only its hash is stored:\n\n{tok}\n")
        return 0
    if a.cmd == "server":
        from atun.cli.servercmd import run as server_run
        svc = a.rest[0] if a.action in ("logs", "restart") and a.rest else ""
        targs = a.rest + [x for sc in a.scope for x in ("--scope", sc)] + (["--days", str(a.days)] if a.days is not None else [])
        return server_run(a.action, targs if a.action == "token" else (a.rest if a.action == "config" else []), detach=a.detach, build=a.build, no_gpu=a.no_gpu, follow=a.follow,
                          tail=a.tail, service=svc, verbose=a.verbose, check=not a.no_check)
    if a.cmd == "serve":
        if a.docker:
            from atun.cli.servercmd import run as server_run
            return server_run("up", detach=a.detach, no_gpu=a.no_gpu)
        if a.http:
            from atun.server.remote import main as serve_http
            return serve_http(a.host, a.port)
        from atun.server.mcp import main as serve
        return serve()
    if a.cmd == "ask":
        from atun.core.agent import ProjectAgent
        from atun.llm.ollama import ensure_ready
        from atun.runtime.session import Session
        ensure_ready(lambda m: print(f"[atun] {m}", file=sys.stderr))
        sess = Session(root=Path(a.dir or ".").resolve(), plan_only=not a.auto and a.mode in (None, "manual"),
                       mode="auto" if a.auto else (a.mode or "manual"), on_event=lambda m: print(f"[atun] {m}", file=sys.stderr))
        print(ProjectAgent(sess).ask(a.question, typed=a.question, on_event=lambda m: print(f"[atun] {m}", file=sys.stderr)))
        return 0
    if a.cmd == "exec":
        from atun.code.languages import by_extension
        l = by_extension(a.file)
        res = run_code(open(a.file).read(), a.lang or (l.name if l else "python"))
        print(res["stdout"], end="")
        print(res["stderr"], end="", file=sys.stderr)
        return res["exit_code"]
    res = run_task(a.task, a.lang, a.attempts, a.stdin, on_event=lambda m: print(f"[atun] {m}", file=sys.stderr))
    print(res["code"])
    print(f"\n# success={res['success']} attempts={res['attempts']} dir={res['run_dir']}", file=sys.stderr)
    return 0 if res["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
