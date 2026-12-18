"""Command permission policy for the agent's shell tool (Claude Code-style: allow / ask / deny).

Read-only inspection (incl. AWS/GCP describe/list/get) runs freely. Anything that could change state
asks the user first. A small deny-list is never allowed. Pure functions, easy to test.
"""
import re
import shlex
from typing import List, Optional, Tuple

ALLOW, ASK, DENY = "allow", "ask", "deny"

_META = re.compile(r"[;&|<>`\n]|\$\(")
_DENY = [
    r"\bsudo\b", r"\bmkfs", r"\bdd\b.*\bof=/dev", r"\bshutdown\b", r"\breboot\b", r":\(\)\s*\{",
    r"\brm\s+(-\w+\s+)*(/|~|\$HOME)(\s|$)", r"\bchmod\s+-R\s+7?77\s+/", r"(curl|wget)[^|]*\|\s*(sudo\s+)?(ba)?sh",
]
METADATA = r"169\.254\.169\.254|169\.254\.170\.2\b|metadata\.google\.internal|metadata\.goog\b|100\.100\.100\.200|fd00:ec2::254|instance-data\.ec2\.internal"
METADATA_RX = re.compile(METADATA, re.I)
_DENY.append(r"(?i)(curl|wget|http|https|nc|ncat|socat|telnet|fetch|python3?|node|perl|ruby|php|lwp-request)\b[^\n]*(" + METADATA + ")")      # a VM's own credentials are not the agent's to read
REGENERABLE = {".terraform", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}          # tool caches only: build/, dist/, node_modules/ can hold hand-made content and still ask


def regenerable_rm(cmd: str) -> bool:
    """`rm -rf .terraform`: deleting a folder some tool simply recreates, named by a plain relative path (no .., no wildcard, no variable). Everything else
    (a state file, a lock file, your sources) still asks."""
    t = _tokens(cmd) or cmd.split()
    if len(t) < 2 or t[0].split("/")[-1] != "rm":
        return False
    flags = [x for x in t[1:] if x.startswith("-")]
    paths = [x for x in t[1:] if not x.startswith("-")]
    if not paths or any(not re.fullmatch(r"-[rRf]+|--recursive|--force", f) for f in flags):
        return False
    for p in paths:
        if p.startswith(("/", "~")) or ".." in p.split("/") or any(ch in p for ch in "*?[]{}$`\\"):
            return False
        parts = [x for x in p.split("/") if x not in ("", ".")]
        if not parts or parts[-1] not in REGENERABLE:
            return False
    return True


_LOCAL_READ = {"ls", "cat", "head", "tail", "wc", "grep", "rg", "pwd", "which", "file", "tree", "stat", "du",
               "df", "date", "whoami", "uname", "diff", "sort", "uniq", "cut", "basename", "dirname", "realpath",
               "echo", "hostname", "id", "type", "jq", "column", "cd", "true", "false", "sleep"}      # cd: only moves; paths it names are still judged by the jail
_GIT_READ = {"status", "log", "diff", "show", "branch", "remote", "ls-files", "blame", "rev-parse", "describe",
             "tag", "config", "shortlog"}
_AWS_READ = ("describe", "list", "get", "head", "batch-get", "lookup", "search", "query", "scan", "filter-log-events",
             "tail", "validate", "estimate", "check", "simulate", "select", "wait")
_AWS_SENSITIVE = {"get-secret-value", "get-password-data", "get-parameter", "get-parameters",
                  "get-parameters-by-path", "get-credentials-for-identity", "get-session-token", "get-login-password",
                  "get-authorization-token", "get-federation-token", "get-login"}
_GCLOUD_READ = {"list", "describe", "get", "read", "get-value", "get-iam-policy", "list-tags"}
_GCLOUD_WRITE = {"create", "delete", "update", "deploy", "add", "remove", "set", "start", "stop", "reset", "resize",
                 "patch", "import", "export", "ssh", "scp", "submit", "execute", "cancel", "replace", "apply",
                 "add-iam-policy-binding", "remove-iam-policy-binding", "set-iam-policy", "login", "revoke"}
_AZ_READ = {"show", "list", "list-locations", "list-sizes", "exists", "what-if", "validate", "get-versions", "version", "list-definitions", "check-name-availability"}
_AZ_WRITE = {"create", "delete", "update", "set", "add", "remove", "start", "stop", "restart", "deallocate", "deploy", "login", "logout", "purge",
             "import", "export", "invoke", "run", "scale", "swap", "upgrade", "assign", "cancel", "reset", "regenerate", "recover", "restore",
             "up", "ssh", "apply", "approve", "attach", "detach", "move", "rotate", "revoke"}
_AZ_SECRET = {"list-keys", "list-credentials", "get-access-token", "list-connection-strings", "list-publishing-credentials", "list-sas",
              "show-connection-string", "list-keys-and-secrets", "credential", "generate-sas"}
_KUBECTL_READ = {"get", "describe", "logs", "top", "explain", "version", "config", "api-resources", "cluster-info"}
_TF_READ = {"plan", "show", "validate", "output", "state", "version", "providers", "graph"}


_SAFE_REDIRECT = re.compile(r"(?<![\w>&])(?:\d?>|&>)\s*/dev/null(?![\w/.-])|(?<![\w>])\d?>&\d(?!\w)")        # 2>/dev/null  >/dev/null  &>/dev/null  2>&1


_REDIRECT_FILE = re.compile(r"(?<![\w>&<])(\d?>>?)\s*([A-Za-z0-9_./~+-]+)(?![\w./~+-])")       # > file   >> file   2> file  (a plain literal path only)
_BENIGN_SUFFIX = (".log", ".out", ".txt", ".err", ".pid")


def benign_redirect(target: str) -> bool:
    """A redirect target that may be remembered with an 'always' answer: a log/output file or anything under /tmp. Others (src/index.ts, ~/.bashrc)
    are asked every time, because truncating them behind the edit tools' back is not what 'always run npm' meant."""
    t = target.strip()
    return not t.startswith("-") and (t.startswith(("/tmp/", "/var/tmp/")) or t.endswith(_BENIGN_SUFFIX)) and ".." not in t.split("/")


def has_background_job(cmd: str) -> bool:
    """A lone `&` outside quotes (`a &`, `a & b`): not `&&`, `2>&1`, `&>`."""
    bare = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "", cmd)
    return bool(re.search(r"(?<![&>|])&(?![&>])", bare))


def split_compound_ex(cmd: str) -> Optional[Tuple[List[str], List[str]]]:
    """(the simple commands, the files they redirect output to) of a pipeline or list: `a | b`, `a && b`, `a || b`, `a; b`, `a & b`, one per line, with
    harmless redirects (`2>/dev/null`, `2>&1`) removed and `> plain/path` recorded as a write. None when something hides what will run: `$(..)`,
    backticks, process substitution, subshells or groups, input redirection, a redirect target that is not a plain literal path. Quotes and
    backslashes are respected, so `grep "a|b" f` is ONE command."""
    c = _SAFE_REDIRECT.sub(" ", cmd)
    redirects: List[str] = []

    # only outside quotes: a quoted ">" is text. Work on a copy where quoted spans are blanked out, then cut the same spans from `c`.
    mask = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", lambda m: "_" * len(m.group(0)), c)
    spans = [(m.start(), m.end(), m.group(2)) for m in _REDIRECT_FILE.finditer(mask)]
    for st, en, _t in reversed(spans):
        redirects.insert(0, c[st:en].lstrip("0123456789>").strip())
        c = c[:st] + " " + c[en:]
    segs: List[str] = []
    cur: List[str] = []
    quote, i, n = "", 0, len(c)

    def cut() -> None:
        part = "".join(cur).strip()
        if part:
            segs.append(part)
        cur.clear()
    while i < n:
        ch = c[i]
        if quote == "'":
            cur.append(ch)
            quote = "" if ch == "'" else quote
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                cur.append(c[i:i + 2])
                i += 2
                continue
            if ch == "`" or c.startswith("$(", i):
                return None
            cur.append(ch)
            quote = "" if ch == '"' else quote
        elif ch == "\\":
            cur.append(c[i:i + 2])
            i += 2
            continue
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch == "`" or c.startswith(("$(", "<(", ">("), i) or ch in "(){}<>":
            return None
        elif ch in ";\n":
            cut()
        elif ch == "|":
            if c.startswith("|&", i):
                return None
            cut()
            i += 2 if c.startswith("||", i) else 1
            continue
        elif ch == "&":
            cut()                                            # `a && b`, or a lone `&`: the job goes to the background, what runs is still the visible command
            i += 2 if c.startswith("&&", i) else 1
            continue
        else:
            cur.append(ch)
        i += 1
    if quote:
        return None
    cut()
    return (segs, redirects) if segs else None


def split_compound(cmd: str) -> Optional[List[str]]:
    """The simple commands of a pipeline or list, or None when it also writes to a file or hides what runs (see split_compound_ex)."""
    r = split_compound_ex(cmd)
    return r[0] if r and not r[1] else None


def is_compound(cmd: str) -> bool:
    """Does the command contain shell operators (pipes, lists, redirects, substitution)?"""
    return bool(_META.search(cmd))


_RISKY_ENV = re.compile(r"^(PATH|LD_\w*|DYLD_\w*|PYTHON\w*|NODE_\w*|BASH_ENV|ENV|SHELL|IFS|HOME|PERL5?\w*|RUBY\w*|GIT_\w*|NPM_CONFIG\w*)=", re.I)


def _tokens(cmd: str):
    try:
        t = shlex.split(cmd)
    except ValueError:
        return None
    return _strip_wrappers(t)


def _strip_wrappers(t: List[str]) -> List[str]:
    """`MOCK=1 nohup npm run dev` is judged (and remembered) as `npm run dev`: harmless variables and nohup only change how it is run. Variables that
    change WHICH program runs (PATH, LD_PRELOAD, PYTHONPATH, NODE_OPTIONS...) are left in place, so such a command is never mistaken for a known one."""
    i = 0
    while i < len(t) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t[i]) and not _RISKY_ENV.match(t[i]):
        i += 1
    if i < len(t) and t[i] == "nohup":
        i += 1
    return t[i:] if i and i < len(t) else t


def _aws(t) -> Tuple[str, str]:
    # strip global option values like --region x --profile y
    clean, skip = [], False
    for a in t[1:]:
        if skip:
            skip = False
            continue
        if a in ("--region", "--profile", "--output", "--endpoint-url", "--query", "--filters", "--filter"):
            skip = True
            continue
        if a.startswith("--"):
            clean.append(a)
            continue
        clean.append(a)
    pos = [a for a in clean if not a.startswith("--")]
    if "--with-decryption" in clean:
        return ASK, "reads decrypted secret values"
    if len(pos) < 1:
        return ALLOW, ""
    svc, op = pos[0], pos[1] if len(pos) > 1 else ""
    if svc in ("help", "configure") and op in ("", "list", "list-profiles", "get"):
        return ALLOW, ""
    if op in _AWS_SENSITIVE:
        return ASK, "returns sensitive material"
    if "--dry-run" in clean:
        return ALLOW, "dry run"
    if svc == "s3":
        return (ALLOW, "") if op in ("ls",) else (ASK, f"aws s3 {op} changes S3 data")
    if svc == "logs" and op in ("start-query", "stop-query"):
        return ALLOW, "Logs Insights query: reads logs only"
    if svc == "sts" and op == "get-caller-identity":
        return ALLOW, ""
    if op.startswith(_AWS_READ):
        return ALLOW, ""
    return ASK, f"aws {svc} {op} may change cloud resources"


_INFO_FLAGS = {"--version", "-version", "-V", "-v", "--help", "-h", "version"}
_SED_SAFE = re.compile(r"^[\sA-Za-z0-9,;$!{}=~+^-]*$")


def sed_reads_only(args: List[str]) -> bool:
    """sed that only prints (`sed -n '170,220p' file`, `sed 's/a/b/' file`): no -i / --in-place, no script file (-f), and no `w`, `W`, `e`,
    `r`, `R` command or `s///w` / `s///e` flag in the script, since those write files or run commands."""
    scripts: List[str] = []
    files = False
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            if a.startswith(("--in-place", "--file", "--line-length")):
                return False
            if a in ("--expression",) and i + 1 < len(args):
                scripts.append(args[i + 1])
                i += 1
            elif a.startswith("--expression="):
                scripts.append(a.split("=", 1)[1])
        elif a.startswith("-") and len(a) > 1:
            for k, ch in enumerate(a[1:], 1):
                if ch in "if":
                    return False
                if ch == "e":
                    rest = a[k + 1:] or (args[i + 1] if i + 1 < len(args) else "")
                    scripts.append(rest)
                    i += 0 if a[k + 1:] else 1
                    break
                if ch not in "nEsurz":                        # anything else (-l N takes a value, -f/-i write or read scripts) asks
                    return False
        elif not scripts and not files:
            scripts.append(a)
            files = True
        i += 1
    if not scripts:
        return False
    for sc in scripts:
        m = re.sub(r"s(.)(?:\\.|(?!\1).)*\1(?:\\.|(?!\1).)*\1([A-Za-z0-9]*)", lambda x: "s" + ("W" if re.search("[weWE]", x.group(2)) else ""), sc)
        m = re.sub(r"y(.)(?:\\.|(?!\1).)*\1(?:\\.|(?!\1).)*\1", "y", m)
        m = re.sub(r"/(?:\\.|[^/])*/[IM]*", "", m)                 # address regexes: their letters are patterns, not commands
        if not _SED_SAFE.match(m) or re.search(r"(^|[;{}\s0-9$,!])[wWeErR]($|[\s;}])", m) or "W" in m:
            return False
    return True


_LOCAL_URL = re.compile(r"^(https?://)?(localhost|127\.\d+\.\d+\.\d+|\[::1\])(:\d+)?([/?#].*)?$", re.I)


def curl_local_read(args: List[str]) -> bool:
    """curl that only reads from this machine (`curl -s -o /dev/null -w '%{http_code}' http://localhost:3000/`): every URL is localhost/127.x, the method is
    GET/HEAD, nothing is uploaded and no file is written (output only to /dev/null)."""
    urls, i = [], 0
    while i < len(args):
        a = args[i]
        if a in ("-X", "--request"):
            if i + 1 >= len(args) or args[i + 1].upper() not in ("GET", "HEAD"):
                return False
            i += 1
        elif a in ("-o", "--output"):
            if i + 1 >= len(args) or args[i + 1] != "/dev/null":
                return False
            i += 1
        elif a in ("-w", "--write-out", "-m", "--max-time", "--connect-timeout", "-H", "--header", "-A", "--user-agent", "--retry"):
            i += 1
        elif a.startswith("--") and a.split("=")[0] in ("--data", "--data-raw", "--data-binary", "--data-urlencode", "--form", "--upload-file", "--output-dir",
                                                       "--config", "--remote-name", "--cookie-jar", "--proxy", "--unix-socket", "--next", "--json", "--dump-header"):
            return False
        elif a.startswith("-") and not a.startswith("--") and len(a) > 1:
            if any(c in a[1:] for c in "dFTKOoDbcxuZ") and a not in ("-I",):
                return False                              # -d/-F/-T upload, -K config, -O/-o write files, -D/-c dump headers/cookies, -x proxy
        elif not a.startswith("-"):
            urls.append(a)
        i += 1
    return bool(urls) and all(_LOCAL_URL.match(u) for u in urls)


def _az(t: List[str]) -> Tuple[str, str]:
    """Azure CLI: the verb is the last words (`az vm list`, `az group show`); keys, tokens and secrets always ask."""
    pos = [a for a in t[1:] if not a.startswith("-")]
    if not pos:
        return ALLOW, ""
    if pos[:2] == ["keyvault", "secret"] and pos[2:3] in (["show"], ["download"]):
        return ASK, "reads a secret value"
    if any(a in _AZ_SECRET for a in pos) or ("secret" in pos and "show" in pos) or ("keys" in pos and "list" in pos):
        return ASK, "returns keys, tokens or secret material"
    if pos[0] in ("version", "help", "find") or pos[:2] in (["account", "show"], ["account", "list"], ["account", "list-locations"], ["config", "get"]):
        return ALLOW, ""
    if pos[0] == "rest":
        method = next((t[i + 1].lower() for i, a in enumerate(t) if a in ("--method", "-m") and i + 1 < len(t)), "get")
        return (ALLOW, "") if method == "get" else (ASK, f"az rest {method.upper()} changes cloud resources")
    verbs = set(pos[1:])
    if verbs & _AZ_WRITE:
        return ASK, f"az {' '.join(pos[:3])} may change cloud resources"
    if verbs & _AZ_READ or pos[-1].startswith(("show-", "list-")):
        return ALLOW, ""
    return ASK, f"az {' '.join(pos[:3])} may change cloud resources"


def deny_reason(text: str) -> Optional[str]:
    """Scan arbitrary text (a command line, or a whole script's source) for the hard deny-list. None if clean."""
    for pat in _DENY:
        if re.search(pat, text):
            if re.search(r"\bsudo\b", text):
                return ("blocked by safety policy: atun never runs sudo, in any mode. Do NOT retry it or a variant (sudo -n ...). If the work needs it, for example a file "
                        "owned by root, tell the user the exact command to run themselves (`sudo chown $USER <path>`), then continue once they say it is done.")
            return "blocked by safety policy (always refused: do not retry it or a variant; do the rest, or tell the user what they would need to run)"
    return None


def classify(cmd: str) -> Tuple[str, str]:
    """-> (ALLOW|ASK|DENY, reason)."""
    c = cmd.strip()
    if not c:
        return DENY, "empty command"
    why = deny_reason(c)
    if why is not None:
        return DENY, why
    if not _tokens(c):
        return ASK, "unparseable command"
    if _META.search(c):                                   # a pipeline or list is as safe as its parts: all read-only = read-only
        ex = split_compound_ex(c)
        if ex is None:
            return ASK, "uses shell operators (pipes/redirects/substitution)"
        parts, files = ex
        worst: Tuple[str, str] = (ASK, f"writes output to {', '.join(files)}") if files else (ALLOW, "")
        for part in parts:
            d, why = _classify_simple(part)
            if d == DENY:
                return DENY, why
            if d == ASK and worst[0] == ALLOW:
                worst = (ASK, why)
        if worst[0] == ALLOW and has_background_job(c):
            return ASK, "starts a background job"                  # read-only parts, but it keeps running after the answer: that is the user's call
        return worst if worst[0] == ALLOW or files else (ASK, f"{worst[1]} (part of a command with pipes or &&)")
    return _classify_simple(c)


def _classify_simple(c: str) -> Tuple[str, str]:
    """One command with no shell operators left in it (the quote-aware parser removed them, or there were none)."""
    t = _tokens(c)
    if not t:
        return ASK, "unparseable command"
    prog = t[0].split("/")[-1]
    if prog in _LOCAL_READ:
        return ALLOW, ""
    if len(t) == 2 and t[1] in _INFO_FLAGS and "/" not in prog:         # `node --version`, `npm -v`, `python -V`, `cargo --help`: they print and exit
        return ALLOW, ""
    if prog == "sed":
        return (ALLOW, "") if sed_reads_only(t[1:]) else (ASK, "sed may write files")
    if prog == "curl":
        return (ALLOW, "local request") if curl_local_read(t[1:]) else (ASK, "curl reaches the network or writes a file")
    if prog == "find":
        bad = {"-exec", "-execdir", "-delete", "-ok", "-fprint", "-fprintf"}
        return (ASK, "find with side effects") if bad & set(t) else (ALLOW, "")
    if prog == "git":
        sub = next((a for a in t[1:] if not a.startswith("-")), "")
        if sub == "branch" and any(a in t for a in ("-d", "-D", "-m", "-M")):
            return ASK, "git branch modification"
        if sub == "config" and not any(a in t for a in ("--get", "--list", "-l")):
            return ASK, "git config write"
        return (ALLOW, "") if sub in _GIT_READ else (ASK, f"git {sub} changes the repo")
    if prog == "aws":
        return _aws(t)
    if prog == "gcloud":
        pos = [a for a in t[1:] if not a.startswith("-")]
        if any(a in _GCLOUD_READ for a in pos) and not any(a in _GCLOUD_WRITE for a in pos):
            return ALLOW, ""
        if pos[:2] in (["config", "list"], ["auth", "list"], ["projects", "list"]):
            return ALLOW, ""
        return ASK, "gcloud command may change cloud resources"
    if prog == "az":
        return _az(t)
    if prog == "bq":
        pos = [a for a in t[1:] if not a.startswith("-")]
        if pos and pos[0] in ("ls", "show", "head"):
            return ALLOW, ""
        if pos and pos[0] == "query" and "--dry_run" in t:
            return ALLOW, "dry run"
        return ASK, "bq may run queries/modify datasets"
    if prog == "gsutil":
        pos = [a for a in t[1:] if not a.startswith("-")]
        return (ALLOW, "") if pos and pos[0] in ("ls", "stat", "du", "cat", "hash") else (ASK, "gsutil may change data")
    if prog == "kubectl":
        pos = [a for a in t[1:] if not a.startswith("-")]
        return (ALLOW, "") if pos and pos[0] in _KUBECTL_READ else (ASK, "kubectl may change the cluster")
    if prog == "terraform":
        pos = [a for a in t[1:] if not a.startswith("-")]
        if pos and pos[0] == "state" and (len(pos) < 2 or pos[1] not in ("list", "show")):
            return ASK, "terraform state change"
        if pos[:2] in (["workspace", "show"], ["workspace", "list"]):
            return ALLOW, ""
        return (ALLOW, "") if pos and pos[0] in _TF_READ else (ASK, "terraform may change infrastructure")
    return ASK, f"'{prog}' is not on the read-only list"


# "Always" has two levels. Narrow: the first two words (`pytest -q` also covers `pytest tests/`; `git commit` never covers `git push`).
# Program-wide: every `<program> ...` command. Plain file utilities get it by default; the user can choose it for other programs, except
# the ones below, because approving them wholesale would approve ANYTHING (they run other programs, arbitrary code, or reach the network).
WHOLE_PROGRAM = {"touch", "mkdir", "cp", "mv", "chmod"}
NEVER_WIDE = {
    "python", "python2", "python3", "pypy", "pypy3", "node", "nodejs", "deno", "bun", "bash", "sh", "zsh", "fish", "dash", "ksh", "csh", "tcsh",
    "perl", "ruby", "php", "lua", "env", "xargs", "exec", "eval", "source", "nohup", "timeout", "watch", "time", "nice", "sudo", "su", "doas",
    "ssh", "scp", "sftp", "rsync", "nc", "ncat", "netcat", "telnet", "curl", "wget", "npx", "pip", "pip3", "uv", "uvx", "pipx", "poetry",
    "rm", "dd", "kill", "killall", "pkill", "sed", "awk", "find", "tee", "xdg-open", "open", "docker", "podman", "kubectl", "aws", "gcloud",
    "az", "bq", "gsutil", "terraform", "helm", "pulumi",
}


def program_of(cmd: str) -> str:
    t = _tokens(cmd) or cmd.split()
    return t[0].split("/")[-1] if t else ""


def can_widen(cmd: str) -> bool:
    """May the user answer 'every command of this program'? Not for interpreters/wrappers/network/cloud, not for a script path
    (`./deploy.sh`: the file can change), not for a compound command, not for a dangerous form."""
    t = _tokens(cmd) or cmd.split()
    prog = program_of(cmd)
    return bool(t) and "/" not in t[0] and prog not in NEVER_WIDE and not _META.search(cmd) and auto_ok(cmd)


def prefix_key(cmd: str) -> str:
    """The narrow key (the program itself for WHOLE_PROGRAM utilities, else the first two words)."""
    t = _tokens(cmd) or cmd.split()
    if t and program_of(cmd) in WHOLE_PROGRAM:
        return program_of(cmd)
    return " ".join(t[:2])


def valid_key(key: str) -> bool:
    """A stored key is a program (one word, not in NEVER_WIDE) or a two-word prefix; anything else is dropped when loading."""
    parts = key.split()
    if len(parts) == 1:
        return "/" not in key and key not in NEVER_WIDE
    return len(parts) == 2 and not _META.search(key)


def has_inline_script(cmd: str) -> bool:
    """True when a compound command parses (its pipes/lists resolve) but one of its parts still contains a shell metacharacter —
    only possible because it was inside quotes (`python3 -c "...\\n..."`, `perl -e '...;...'`): an inline interpreter script,
    not a command whose text itself hides what runs. Distinguished from a genuinely unparseable compound (backticks, `$(...)`,
    a subshell, an unresolved redirect), where split_compound_ex returns None and this is False."""
    ex = split_compound_ex(cmd)
    return bool(ex) and any(_META.search(p) for p in ex[0])


def script_session_ok(cmd: str) -> bool:
    """May an inline-script compound command run without asking, once the user has approved 'inline scripts' for the rest of
    the session? Every non-read-only part must still be ordinary auto-mode work: nothing repeat_blocked (destructive verbs,
    secret reads, infrastructure applies) and nothing auto mode refuses outright (cloud CLIs, in-place edits, global installs...),
    and any redirect must be benign. The script's own content is never inspected further: that risk is what the user accepted."""
    ex = split_compound_ex(cmd)
    if not ex or not all(benign_redirect(f) for f in ex[1]):
        return False
    return all(classify(p)[0] == ALLOW or (auto_ok(p) and not repeat_blocked(p)) for p in ex[0])


def approved_by(cmd: str, approved) -> bool:
    """Is this command covered by the user's 'always' answers? Never a compound command; a program-wide approval never covers a
    dangerous form of the command (`chmod -R`, `git push`, `rm -rf` are refused by auto_ok whatever was approved)."""
    if _META.search(cmd):
        ex = split_compound_ex(cmd)
        if not ex or not all(benign_redirect(f) for f in ex[1]):
            return False
        return all(classify(p)[0] == ALLOW or _approved_simple(p, approved) for p in ex[0])       # every part read-only or approved by the user
    return _approved_simple(cmd, approved)


def _approved_simple(cmd: str, approved) -> bool:
    prog = program_of(cmd)
    if prog in _CLOUD_PROGS and repeat_blocked(cmd):          # a cloud approval never covers a delete, a secret read or an infrastructure apply
        return False
    if prog in approved and prog not in NEVER_WIDE and "/" not in ((_tokens(cmd) or cmd.split() or [""])[0]) and auto_ok(cmd):
        return True
    return prefix_key(cmd) in approved and (prefix_key(cmd) not in WHOLE_PROGRAM or auto_ok(cmd))


_CLOUD_PROGS = {"aws", "gcloud", "bq", "gsutil", "kubectl", "terraform", "az", "helm", "pulumi", "docker"}
_AUTO_BLOCK = [
    r"\bgit\s+(-C\s+\S+\s+)?(push|reset|clean|restore|stash|checkout|revert|rm|branch\s+-D|rebase|filter-branch|switch\s+(-f|--force|--discard-changes)|apply\s+(-R|--reverse))",
    r"\bawk\s+-i\s+inplace", r"\btruncate\b",              # sed/perl in-place edits are detected by in_place_edit() below
    r"\brm\s+(-\w*[rRf]\w*)", r"\b(chmod|chown)\s+-R", r"\bkill(all)?\b", r"\bdocker\s+(rm|rmi|system|volume)",
    r"\b(pip|npm|gem|cargo)\s+(uninstall|publish)", r"\b(npm|pip)\s+install\s+(-g|--global)", r"\bdrop\s+(table|database)",
    r"\b(apt|apt-get|aptitude|dnf|yum|zypper|apk|pacman|snap|brew|flatpak)\s+(-\S+\s+)*(install|remove|purge|upgrade|dist-upgrade|full-upgrade|autoremove|add|del|update)\b",      # the SYSTEM's packages: the user decides
    r"\bpacman\s+-[A-Za-z]*[SRU]\b",
    r"\b(scp|rsync|ssh|nc|ncat)\b",
]


_ARG_TAKING = {"sed": set("efl"), "perl": set("IMmDdFlx0e")}      # option letters whose value follows (or is attached): scanning stops there


def in_place_edit(cmd: str) -> bool:
    """Does `cmd` run sed or perl with its in-place option (-i, -pi, -i.bak, -ni, --in-place)? Parsed per option, so `perl -Ilib`
    (an include path, not -i) and `sed -n 's/a/b/p'` are not mistaken for it."""
    t = _tokens(cmd) or cmd.split()
    prog = ""
    for tok in t:
        base = tok.split("/")[-1]
        if tok in (";", "&&", "||", "|", "&"):
            prog = ""
        elif base in _ARG_TAKING and not prog:
            prog = base
        elif prog and tok.startswith("--"):
            if prog == "sed" and tok.startswith("--in-place"):
                return True
        elif prog and tok.startswith("-") and len(tok) > 1:
            for ch in tok[1:]:
                if ch == "i":
                    return True
                if ch in _ARG_TAKING[prog]:
                    break
    return False


_DESTRUCTIVE_VERB = re.compile(r"(?<![\w-])(delete|terminate|destroy|purge|drop|remove|rm|deregister|detach|revoke|truncate|wipe|force-unlock|taint|untaint|"
                               r"delete-\w+|remove-\w+|terminate-\w+|deregister-\w+)(?![\w])", re.I)
_SECRET_READ = re.compile(r"get-secret-value|get-parameters?(-by-path)?\b|--with-decryption|\bsecrets?\s+(access|versions\s+access)|keyvault\s+secret\s+(show|download)|"
                          r"get-login-password|get-authorization-token|get-access-token|print-access-token|print-identity-token|list-keys", re.I)
_TF_APPLY = re.compile(r"\b(terraform|tofu|terragrunt)\b.*\b(apply|destroy|import|state\s+(rm|mv|push))\b|\bpulumi\s+(up|destroy)\b|\bhelm\s+(uninstall|delete|rollback)\b|\bkubectl\s+(delete|drain|cordon|replace|apply)\b", re.I)


def repeat_blocked(cmd: str) -> bool:
    """Must this command ask EVERY time, whatever the user answered before? Destructive verbs, secret reads, infrastructure applies, and everything
    auto mode never runs unasked (git push, rm -rf, in-place edits, system or global installs, ssh/scp). An approval is for ordinary work (a deploy, a build,
    `docker compose up`), never a licence to delete things or read secrets later under the same two words (`gcloud run` ... `services delete`)."""
    if in_place_edit(cmd) or any(re.search(p, cmd) for p in _AUTO_BLOCK):
        return True
    if re.search(r"\b(pip3?|python3?\s+-m\s+pip)\s+install\b", cmd) and not re.search(r"(\.venv|\bvenv|\benv)/bin/", cmd):
        return True
    t = _tokens(cmd) or cmd.split()
    prog = (t[0].split("/")[-1]) if t else ""
    if prog in _CLOUD_PROGS:
        return bool(_DESTRUCTIVE_VERB.search(cmd) or _SECRET_READ.search(cmd) or _TF_APPLY.search(cmd))
    return False


def auto_ok(cmd: str) -> bool:
    """In AUTO mode, may this ASK-class command run without prompting? Cloud CLIs never; dangerous local never.
    A pipeline/list (`a && b`) is only ok when EVERY part is (a cloud CLI, a secret read or a destructive verb hiding
    behind an innocuous first command, e.g. `python3 -c ... && aws secretsmanager get-secret-value ...`, must still
    ask, even though the first part alone would not). A command atun's own tools wrap in a `(...)` subshell (not the
    model's own shell text) is judged the same as before: by its parts' text, not refused just because it cannot be
    split into named parts here."""
    if _META.search(cmd):
        ex = split_compound_ex(cmd)
        if ex:
            parts, redirects = ex
            if len(parts) > 1 or redirects:         # a real pipeline/list/redirect, not a lone part whose metacharacter is only inside quotes
                return all(regenerable_rm(p) or (auto_ok(p) and not repeat_blocked(p)) for p in parts)      # a tool cache may be removed inside a list; an approval of rm is still never remembered
    t = _tokens(cmd) or cmd.split()
    prog = (t[0].split("/")[-1]) if t else ""
    if prog in _CLOUD_PROGS:
        return False
    if in_place_edit(cmd):
        return False                                   # edits files behind the edit tools' back (no read-before-edit, no undo): the user decides
    if re.search(r"\b(pip3?|python3?\s+-m\s+pip)\s+install\b", cmd) and not re.search(r"(\.venv|\bvenv|\benv)/bin/", cmd):
        return False                                   # installs into the machine's own Python: the user decides
    if regenerable_rm(cmd):
        return True
    return not any(re.search(p, cmd) for p in _AUTO_BLOCK)
