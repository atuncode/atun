#!/usr/bin/env bash
# One-time setup: creates a private venv, installs atun's libraries into it, and puts an `atun` launcher on your PATH.
# It tells you each step as it goes, shows the install progress, and can be interrupted at any time (Ctrl+C): run it again and it continues.
# No activation needed afterwards, and no build step (the launcher points Python at this folder, so edits apply at once).
#   ./install.sh            core libraries
#   ./install.sh --docs     plus the document and image libraries (pillow, matplotlib, ...) for scripts the agent writes
#   ./install.sh --browser  plus Playwright and Chromium: the browse/browser scraping tools and designed PDFs (flags can be combined)
#   ./install.sh --dev      plus pytest, ruff, mypy, pyte (run the tests and linters from this environment)
#   ./install.sh --setup    then install everything else the agent needs without asking (Chromium, pandoc, git, ...): `atun setup --yes`
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="${ATUN_BIN_DIR:-$HOME/.local/bin}"
PY="$HERE/.venv/bin/python"
LOG="$HERE/.install.log"
EXTRAS=""; BROWSER=0; SETUP=0
for a in "$@"; do
  case "$a" in
    --docs) EXTRAS="${EXTRAS:+$EXTRAS,}docs";;
    --browser) EXTRAS="${EXTRAS:+$EXTRAS,}browser"; BROWSER=1;;
    --dev) EXTRAS="${EXTRAS:+$EXTRAS,}dev";;
    --setup|--yes|-y) SETUP=1;;
    -h|--help) sed -n '2,10p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0;;
    *) echo "install.sh: unknown option '$a' (try --help)" >&2; exit 2;;
  esac
done

# ------------------------------------------------------------------ how it talks
if [ -t 1 ]; then B=$'\033[1m'; D=$'\033[2m'; G=$'\033[32m'; R=$'\033[31m'; Y=$'\033[33m'; Z=$'\033[0m'; else B=""; D=""; G=""; R=""; Y=""; Z=""; fi
case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in *UTF-8*|*utf8*|*UTF8*) OK="✔"; BAD="✘";; *) OK="OK"; BAD="!!";; esac
N=0; TOTAL=6; [ "$BROWSER" = 1 ] && TOTAL=7
step() { N=$((N + 1)); printf '\n%s[%d/%d]%s %s\n' "$B" "$N" "$TOTAL" "$Z" "$1"; }
ok()   { printf '      %s%s%s %s\n' "$G" "$OK" "$Z" "$1"; }
note() { printf '      %s%s%s\n' "$D" "$1" "$Z"; }
fail() { printf '      %s%s %s%s\n' "$R" "$BAD" "$1" "$Z" >&2; }
START=$SECONDS
CHILD=""

# Ctrl+C / kill: stop what is running and say how to go on. Nothing is left half-done that a second run cannot finish.
on_interrupt() {
  trap - INT TERM
  [ -n "$CHILD" ] && kill "$CHILD" 2>/dev/null || true
  [ -t 1 ] && printf '\r\033[K'
  printf '\n%sInterrupted.%s Nothing is broken: run ./install.sh again and it continues (libraries already installed are kept).\n' "$Y" "$Z" >&2
  exit 130
}
trap on_interrupt INT TERM

# ------------------------------------------------------------------ 1. python
step "Checking Python"
PYV="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
no_venv() {
  rm -rf "$HERE/.venv"
  cat >&2 <<MSG
      ${BAD} python3 ${PYV:-?} cannot create a virtual environment with pip on this machine.
         Debian / Ubuntu:   sudo apt install python3-venv python3-pip      (or: python${PYV}-venv)
         Fedora / RHEL:     sudo dnf install python3-pip
         then run ./install.sh again.   (atun needs Python 3.14 or newer)
MSG
  exit 1
}
command -v python3 >/dev/null 2>&1 || no_venv
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 14) else 1)' || { fail "atun needs Python 3.14 or newer, found ${PYV}"; exit 1; }
ok "python3 $PYV ($(command -v python3))"

# ------------------------------------------------------------------ 2. venv (with pip; a half-made one is repaired or recreated)
step "Preparing the private environment (.venv)"
# A venv made by an older Python (the system Python was upgraded since) keeps its old site-packages and breaks: build it again.
if [ -x "$PY" ] && "$PY" -c 'import sys' >/dev/null 2>&1; then
  VV="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  if ls -d "$HERE"/.venv/lib/python3.* >/dev/null 2>&1 && [ ! -d "$HERE/.venv/lib/python$VV" ]; then
    note "the existing .venv was made for another Python version (now $VV): creating it again"
    rm -rf "$HERE/.venv"
  fi
fi
if [ -x "$PY" ] && ! "$PY" -m pip --version >/dev/null 2>&1; then
  note "the existing .venv has no pip (an earlier run was cut short): repairing it"
  "$PY" -m ensurepip --upgrade >/dev/null 2>&1 || rm -rf "$HERE/.venv"
fi
if [ ! -x "$PY" ]; then
  note "creating it (a few seconds)"
  rm -rf "$HERE/.venv"
  python3 -m venv "$HERE/.venv" || no_venv
  "$PY" -m pip --version >/dev/null 2>&1 || no_venv
  ok "created"
else
  ok "already there, reusing it"
fi
"$PY" -m pip install -q --disable-pip-version-check --upgrade pip >/dev/null 2>&1 || note "(pip was not upgraded: offline? continuing with the one that is there)"

# ------------------------------------------------------------------ 3. what to install
step "Reading what atun needs (pyproject.toml)"
REQ="$HERE/.venv/.atun-requirements.txt"
"$PY" - "$HERE/pyproject.toml" "$EXTRAS" <<'PYEND' > "$REQ"
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
try:
    import tomllib
    data = tomllib.loads(text)["project"]
    deps, extras = data["dependencies"], data.get("optional-dependencies", {})
except ImportError:                                   # Python 3.10 has no tomllib: read the two lists by hand
    def block(name):
        m = re.search(r"^" + name + r"\s*=\s*\[(.*?)^\]|^" + name + r"\s*=\s*\[(.*?)\]", text, re.S | re.M)
        return re.findall(r'"([^"]+)"', (m.group(1) or m.group(2)) if m else "")
    deps, extras = block("dependencies"), {"docs": block("docs"), "browser": block("browser"), "dev": block("dev")}
print("\n".join(deps + [d for e in filter(None, sys.argv[2].split(",")) for d in extras.get(e, [])]))
PYEND
COUNT="$(grep -c . "$REQ" || true)"
ok "$COUNT libraries${EXTRAS:+ (plus: ${EXTRAS//,/, })}, and what they depend on"

# ------------------------------------------------------------------ 4. install, with progress
step "Installing the libraries (the slow part: a few minutes on a first install)"
: > "$LOG"
"$PY" -m pip install --disable-pip-version-check --no-input --progress-bar off -r "$REQ" >> "$LOG" 2>&1 &
CHILD=$!
SHOWN=0; FRAME=0; SPIN='|/-\'
while kill -0 "$CHILD" 2>/dev/null; do
  COLLECTED="$(grep -c '^Collecting ' "$LOG" 2>/dev/null || true)"
  if [ -t 1 ]; then
    LAST="$(grep -E '^(Collecting|Downloading|  Downloading|Installing collected|Building wheel|Using cached)' "$LOG" 2>/dev/null | tail -1 | sed -E 's/^ +//; s/ \(from .*//' || true)"
    COLS="${COLUMNS:-$(tput cols 2>/dev/null || echo 80)}"
    LINE="      ${SPIN:$((FRAME % 4)):1} ${COLLECTED} packages · $((SECONDS - START))s · ${LAST:-starting...}"
    printf '\r%s%s\033[K%s' "$D" "${LINE:0:$((COLS - 2))}" "$Z"
    FRAME=$((FRAME + 1))
  else                                                  # not a terminal (a log, CI): one plain line per package
    while IFS= read -r l; do printf '      %s\n' "${l%% (from *}"; done < <(grep -E '^(Collecting|Installing collected)' "$LOG" | tail -n +$((SHOWN + 1)))
    SHOWN="$(grep -cE '^(Collecting|Installing collected)' "$LOG" || true)"
  fi
  sleep 0.25
done
STATUS=0; wait "$CHILD" || STATUS=$?
CHILD=""
[ -t 1 ] && printf '\r\033[K'
if [ "$STATUS" -ne 0 ]; then
  fail "installing the libraries failed (pip exit $STATUS). The last lines of the log:"
  tail -n 15 "$LOG" | sed 's/^/         /' >&2
  printf '      full log: %s\n      (no network? run it again when the connection is back: it continues.)\n' "$LOG" >&2
  exit 1
fi
ok "installed $(grep -c '^Collecting ' "$LOG" || true) packages in $((SECONDS - START))s"

# ------------------------------------------------------------------ (5.) the browser, when asked
if [ "$BROWSER" = 1 ]; then
  step "Installing Chromium for PDFs and the browser tools (a download of ~170 MB)"
  # on a bare Linux server Chromium also needs system libraries; as root with apt that is one flag. Its own progress is shown.
  if [ "$(id -u)" = 0 ] && command -v apt-get >/dev/null 2>&1; then "$PY" -m playwright install --with-deps chromium
  else "$PY" -m playwright install chromium; fi
  ok "Chromium is ready"
fi

# ------------------------------------------------------------------ 5. the launcher
step "Creating the atun command"
mkdir -p "$BIN"
cat > "$BIN/atun" <<LAUNCH
#!/usr/bin/env bash
export PYTHONPATH="$HERE\${PYTHONPATH:+:\$PYTHONPATH}"
export PYTHONPYCACHEPREFIX="\${PYTHONPYCACHEPREFIX:-\$HOME/.cache/atun/pycache}"      # bytecode stays out of the project folder
exec "$PY" -m atun.cli "\$@"
LAUNCH
chmod +x "$BIN/atun"
VERSION="$(PYTHONPATH="$HERE" "$PY" -c 'import atun; print(atun.__version__)')"
ok "atun $VERSION: $BIN/atun"

# ------------------------------------------------------------------ 6. the rest of what the agent needs (Chromium, pandoc, git, ...)
step "The other tools the agent needs (Chromium, pandoc, git, ...)"
if [ "$SETUP" = 1 ]; then
  PYTHONPATH="$HERE" "$PY" -m atun.cli setup --yes || fail "some could not be installed: run \`atun setup\` to see which, and how to install them by hand"
elif PYTHONPATH="$HERE" "$PY" -m atun.cli setup --check >/dev/null 2>&1; then
  ok "all there"
elif [ -t 0 ] && [ -t 1 ]; then
  PYTHONPATH="$HERE" "$PY" -m atun.cli setup --check 2>&1 | sed 's/^/      /' | grep -E "✘|missing" || true
  read -r -p "      Install them now? It shows its progress. [Y/n] " SANS || SANS=n
  case "${SANS:-y}" in [Nn]*) note "skipped: run \`atun setup\` any time";; *) PYTHONPATH="$HERE" "$PY" -m atun.cli setup --yes || true;; esac
else
  note "run \`atun setup\` to install them (Chromium, pandoc, git, ...)"
fi

printf '\n%sDone%s in %ds. %s\n' "$G$B" "$Z" "$((SECONDS - START))" "Log: $LOG"
case ":$PATH:" in
  *":$BIN:"*) echo "Run:  atun        (check everything with: atun doctor)";;
  *)
    LINE="export PATH=\"$BIN:\$PATH\""
    RC="$HOME/.bashrc"; case "${SHELL:-}" in */zsh) RC="$HOME/.zshrc";; esac
    echo
    echo "$BIN is not on your PATH yet, so the shell cannot find \`atun\` (this is normal on a fresh server)."
    if [ -t 0 ] && [ -t 1 ]; then
      read -r -p "Add it to $RC now? [Y/n] " ANS || ANS=n
      case "${ANS:-y}" in
        [Nn]*) ;;
        *) grep -qsF "$LINE" "$RC" || printf '\n# atun\n%s\n' "$LINE" >> "$RC"; echo "added to $RC: open a new shell, or run:  source $RC";;
      esac
    fi
    echo "right now, in this shell:   $LINE"
    echo "keep it for later logins:   echo '$LINE' >> $RC"
    echo "or run it by its full path: $BIN/atun doctor"
    ;;
esac
