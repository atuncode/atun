"""`atun setup`: check everything the agent needs (Python libraries, Chromium, system tools) and install what is missing."""
import sys
from typing import List

from atun.runtime import deps


def run_setup(yes: bool = False, include_optional: bool = False, check_only: bool = False) -> int:
    say = lambda m: print(f"  {m}", file=sys.stderr)       # noqa: E731
    previous, deps._TAIL = deps._TAIL, lambda line: print(f"      {line[:200]}", file=sys.stderr)      # the installers' own output, live: an apt install takes minutes
    try:
        return _setup(yes, include_optional, check_only, say)
    finally:
        deps._TAIL = previous


def _setup(yes: bool, include_optional: bool, check_only: bool, say) -> int:
    rows = [n for n in deps.needs() if n.essential or include_optional]
    absent = [n for n in rows if not n.check()]
    print("atun setup: what the agent needs" + (" (including optional tools)" if include_optional else ""))
    for n in rows:
        ok = n not in absent
        print(f"  {'✔' if ok else '✘'} {n.key:<14} {n.what}" + ("" if ok else ("  [optional]" if not n.essential else "")))
    if not absent:
        print("everything is installed.")
        return 0
    print(f"\n{len(absent)} missing. How each would be installed:")
    for n in absent:
        print(f"  {n.key:<14} {deps.manual_hint(n)}")
    if check_only:
        return 1
    if not yes:
        if not sys.stdin.isatty():
            print("\nnot a terminal: run `atun setup --yes` to install them.")
            return 1
        try:
            if input("\nInstall them now? [Y/n] ").strip().lower() in ("n", "no"):
                return 1
        except (EOFError, KeyboardInterrupt):
            return 1
    failed: List[str] = []
    # python libraries first: Chromium needs playwright, and the others must not wait on a slow download
    for n in sorted(absent, key=lambda x: {"python": 0, "chromium": 1, "system": 2}[x.kind]):
        print(f"\n→ {n.key}")
        if not deps.install(n, say):
            failed.append(n.key)
            print(f"  ✘ could not install {n.key}. By hand:  {deps.manual_hint(n)}")
        else:
            print(f"  ✔ {n.key}")
    if failed:
        print(f"\nstill missing: {', '.join(failed)}")
        return 1
    print("\nall installed. `atun doctor` shows the full picture.")
    return 0
