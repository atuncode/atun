"""`atun modernize [path]`: bring old code up to current idioms with the language's own tools, not with the model.
Python: ruff's safe pyupgrade/pathlib/simplify fixes. Other languages: the linters' modernizing findings are listed (nothing is rewritten blind).
Default is a preview (a diff, nothing written). `--apply` writes the safe fixes, then runs the project's tests and says what to do if they fail."""
import subprocess
import sys
from pathlib import Path
from typing import List

from atun.code import diagnostics as D
from atun.code.diagnostics import DIAG

RULES = "UP,PTH,C4,SIM,RUF,B,F401"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", ".tox", "target"}
CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".c", ".h", ".cpp", ".cc", ".hpp", ".pl", ".pm"}


def files_under(root: Path, target: Path) -> List[Path]:
    if target.is_file():
        return [target]
    out = []
    for p in sorted(target.rglob("*")):
        if p.is_file() and p.suffix.lower() in CODE_EXT and not (set(p.relative_to(root).parts) & SKIP_DIRS):
            out.append(p)
    return out


def run_modernize(path: str = ".", apply: bool = False, out=print, run=subprocess.run) -> int:
    root = Path.cwd().resolve()
    target = (root / path).resolve()
    if root not in (target, *target.parents) or not target.exists():
        out(f"modernize: {path} is not inside this project")
        return 2
    files = files_under(root, target)
    if not files:
        out("modernize: no code files found there")
        return 0
    py = [p for p in files if p.suffix == ".py"]
    others = [p for p in files if p.suffix != ".py"]
    ruff = D.locate(root, "ruff")
    changed = False
    if py:
        if not ruff:
            out("Python: ruff is not installed (`atun setup --all` or `pip install ruff`): skipped")
        else:
            rels = [str(p.relative_to(root)) for p in py]
            base = [ruff, "check", f"--select={RULES}", "--no-cache"]
            if apply:
                r = run(base + ["--fix", "--quiet"] + rels, cwd=root, capture_output=True, text=True)
                changed = True
                out(f"Python: applied ruff's safe fixes to {len(py)} file(s)." + (f"\n{r.stdout.strip()}" if r.stdout.strip() else ""))
            else:
                r = run(base + ["--diff", "--quiet"] + rels, cwd=root, capture_output=True, text=True)
                text = (r.stdout + r.stderr).strip()
                out(text if text else "Python: nothing to modernize.")
                left = run(base + ["--output-format=concise", "--quiet"] + rels, cwd=root, capture_output=True, text=True).stdout.strip()
                if left:
                    out("\nAll findings ([*] = fixed by --apply; the others need a manual change):\n" + left[:3000])
    for p in others[:40]:                                           # the other languages: what the linters say, for you or the agent to act on
        rel = str(p.relative_to(root))
        if p.suffix.lower() not in DIAG:
            continue
        report, ran = D.diagnose(root, rel, fast=False)
        if report:
            out(f"\n{rel}  ({', '.join(ran)})\n{report[:1500]}")
    if len(others) > 40:
        out(f"\n(… {len(others) - 40} more non-Python files not checked: pass a folder or a file)")
    if not apply:
        out("\nThis was a preview; nothing was changed. `atun modernize --apply` writes the safe Python fixes and runs the tests.")
        return 0
    if changed:
        from atun.tools.shell import detect_test_command
        cmd = detect_test_command(root)
        if not cmd:
            out("No test command detected: run your tests yourself before you keep the changes (`git diff` shows them).")
            return 0
        out(f"\nRunning the tests: {cmd}")
        r = run(cmd, cwd=root, shell=True, capture_output=True, text=True)
        if r.returncode == 0:
            out("Tests pass.")
            return 0
        out((r.stdout + r.stderr).strip()[-1500:])
        out("\nTests FAIL after the changes. Review with `git diff`; to drop them: `git checkout -- .` (only if everything uncommitted is from this run).")
        return 1
    return 0


def main_args(argv: List[str]) -> int:
    path = next((a for a in argv if not a.startswith("-")), ".")
    return run_modernize(path, apply="--apply" in argv)


if __name__ == "__main__":
    sys.exit(main_args(sys.argv[1:]))
