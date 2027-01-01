"""Verification by code: after a turn that changed code, the CONTROLLER checks the work and tells the user what it found, instead of
trusting the model's summary. Syntax and lint of the changed files, the project's tests when they may run unasked (auto mode),
and a comparison between what the answer claims ("all tests pass") and what was actually observed.

Modes (ATUN_VERIFY, /verify): off | fast (syntax, quick linters, tests with a time cap) | full (all linters, longer test cap)."""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from langchain_core.messages import BaseMessage

from atun.code.diagnostics import diagnose
from atun.code.repomap import SKIP_DIRS
from atun.config import get_settings
from atun.tools.files import syntax_check
from atun.tools.shell import detect_test_command, exit_code, gated_run, project_dir, with_cd

CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".c", ".h", ".cpp", ".cc", ".hpp", ".java", ".pl", ".pm", ".rb", ".sh", ".php"}
HARD = re.compile(r"\b(F821|F822|F823|F63\d|F7\d\d|E9\d\d)\b|\bundefined name\b|\bcannot find symbol\b|\berror\[E\d+\]")      # lint findings that mean the code is broken
CLAIM = re.compile(r"\b(all (the )?)?tests?\s+(now\s+)?(pass(ed|es|ing)?|are\s+(now\s+)?(passing|green))\b|\bpassing\s+tests?\b|\btest suite\s+passes\b", re.I)


@dataclass
class Report:
    lines: List[str] = field(default_factory=list)       # what was checked and found, one line each
    failed: bool = False                                  # something is broken (feeds back to the model once)
    tests_ran: bool = False
    tests_ok: Optional[bool] = None
    problems: List[str] = field(default_factory=list)    # the details that go back to the model
    style: List[str] = field(default_factory=list)       # outdated/risky idioms in the lines the agent wrote: sent back once, not shown as a failure

    def render(self) -> List[Tuple[bool, str]]:
        return [(not line.startswith(("✗", "!")), line) for line in self.lines]


DELIVERABLE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:docx|pdf|pptx|xlsx|odt|epub|png|svg|html))\b")
MADE = re.compile(r"\b(creat|sav|generat|wrote|writ|updat|produc|export|built|build|regenerat|ready|available|embedded|added)", re.I)


OUTSIDE_TESTED = {"docs", "doc", "examples", "example", "scripts", "script", "samples", "sample", "demo", "demos", ".atun", "workspace"}


FORMAT_ONLY = re.compile(r"\b(E[1-5]\d\d|W[1-3]\d\d|I001|D\d{3}|COM\d+|Q\d{3})\b")      # layout nits: the formatter's job, not worth a model turn
LINE_OF = re.compile(r"^[^:\s]+:(\d+)")


def written_lines(root: Path, rel: str, old: Optional[str]) -> Optional[set]:
    """The line numbers the agent wrote in `rel` this turn (None = the whole file: it created it)."""
    if not old:
        return None
    try:
        new = (root / rel).read_text(errors="replace").splitlines()
    except OSError:
        return set()
    import difflib
    out: set = set()
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, old.splitlines(), new, autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            out.update(range(j1 + 1, j2 + 1))
    return out


def _outside_the_tested_code(rel: str) -> bool:
    """A changed file the project's tests cannot be about: it lives in docs/, examples/, scripts/ ..."""
    return Path(rel).parts[0] in OUTSIDE_TESTED if len(Path(rel).parts) > 1 else False


def _names_in(root: Path, limit: int = 50_000) -> set:
    """The file names anywhere in the project: an answer often says `chart.png` for a file it made in a subfolder."""
    names: set = set()
    for _dir, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        names.update(files)
        if len(names) >= limit:
            break
    return names


def document_problems(sess, answer: str) -> List[str]:
    """Things wrong with the documents of the session: an output older than the source it was built from, and files the answer says were
    made that are not on disk (a summary that claims a PDF the tool never produced)."""
    out = [f"{rel} is OUT OF DATE: its source {src} changed after it was built; regenerate it with doc_write(path='{rel}', source='{src}', overwrite=true)"
           for rel, src in sess.stale_documents()]
    root = Path(sess.root)
    missing: List[str] = []
    anywhere: Optional[set] = None
    for line in (answer or "").splitlines():
        if not MADE.search(line):
            continue
        for name in DELIVERABLE.findall(line):
            if "://" in name or name in missing or (root / name).exists():
                continue
            if "/" not in name:
                anywhere = _names_in(root) if anywhere is None else anywhere
                if name in anywhere:
                    continue
            missing.append(name)
    if missing:
        out.append(f"the answer says {', '.join(missing[:4])} was made, but there is no such file: create it, or correct the answer")
    return out


def _already_allowed(sess, cmd: str) -> bool:
    """A command the user already approved ("always" / "session") or that is read-only runs without asking, in any mode."""
    from atun.security.permissions import ALLOW, approved_by, classify
    return classify(cmd)[0] == ALLOW or approved_by(cmd, sess.approved)


def _test_outcome(cmd: str, output: str) -> Optional[bool]:
    """Did this test run pass? None when it cannot be told: after `| tail` or `;` the exit code belongs to the LAST command, not to the tests."""
    code = exit_code(output)
    if code is None:
        return None
    if code != 0:
        return False
    if not re.search(r"(?<!\|)\|(?!\|)|;", re.sub(r"'[^']*'|\"[^\"]*\"", "", cmd)):
        return True
    if re.search(r"\b[1-9]\d* (failed|errors?)\b|^(FAILED|ERROR) |^[.sxX]*F[.FsxXE]*(\s|$)", output, re.M):
        return False
    return True if re.search(r"\b\d+ passed\b|^test result: ok|^OK\b", output, re.M) else None


def _tests_passed_after_last_edit(messages: List[BaseMessage], test_cmd: str) -> Optional[bool]:
    """True/False when the turn itself ran the tests after its last edit, None when it did not (so the controller must)."""
    last_edit = last_test = -1
    verdict: Optional[bool] = None
    names = {}
    for i, m in enumerate(messages):
        for c in (getattr(m, "tool_calls", None) or []):
            names[c.get("id")] = c
        if m.type != "tool":
            continue
        call = names.get(getattr(m, "tool_call_id", None)) or {}
        name = call.get("name") or getattr(m, "name", "")
        if name in ("edit_file", "replace_lines", "write_file", "multi_edit", "apply_patch", "format_code") and str(m.content).startswith(("edited", "created")):
            last_edit = i
        cmd = str((call.get("args") or {}).get("command", ""))
        is_test = name == "run_tests" or (name == "run_shell" and test_cmd and test_cmd.split()[0] in cmd and ("test" in cmd or "pytest" in cmd))
        if is_test:
            passed = _test_outcome(cmd, str(m.content))
            if passed is not None:
                last_test, verdict = i, passed
    return verdict if last_test > last_edit else None


def run(sess, messages: List[BaseMessage], changed: List[str], answer: str, emit: Callable[[str], None] = lambda m: None,
        mode: Optional[str] = None, edits_since: int = 0) -> Optional[Report]:
    """The report for a finished turn, or None when there is nothing to say (off, or nothing changed and no claim to check)."""
    mode = (mode or get_settings().verify).lower()
    if mode == "off" or sess.plan_only:
        return None
    root = Path(sess.root)
    code_files = [f for f in dict.fromkeys(changed) if Path(f).suffix.lower() in CODE_EXT and (root / f).is_file()][:12]
    claims_pass = bool(CLAIM.search(answer or ""))
    doc_problems = document_problems(sess, answer)
    if not code_files and not claims_pass and not doc_problems:
        return None
    rep = Report()
    if doc_problems:
        rep.failed = True
        rep.problems += doc_problems
        rep.lines += [f"✗ {p[:170]}" for p in doc_problems[:4]]
    fast = mode != "full"
    if code_files:
        emit("(verifying the changes: syntax, lint, tests)")
        bad_syntax: List[str] = []
        hard: List[str] = []
        soft: List[str] = []
        firsts: dict = {}
        for path_, old_ in getattr(sess, "edits", [])[edits_since:]:
            firsts.setdefault(path_, old_)                    # how each file looked before this turn
        for rel in code_files:
            verdict = syntax_check(sess, root / rel)
            if verdict.startswith("SYNTAX ERROR"):
                bad_syntax.append(f"{rel}: {verdict.splitlines()[0][:140]}")
                continue
            text, ran = diagnose(root, rel, timeout=30 if fast else 90, fast=fast)
            mine = written_lines(root, rel, firsts.get(rel)) if rel in firsts else None
            for line in [l for l in text.splitlines() if l.strip() and not l.startswith("[")][:40]:
                if HARD.search(line):
                    hard.append(f"{rel}: {line.strip()[:150]}")
                    continue
                soft.append(f"{rel}: {line.strip()[:150]}")
                m = LINE_OF.match(line.strip())
                if m and not FORMAT_ONLY.search(line) and (mine is None or int(m.group(1)) in mine):
                    rep.style.append(f"{rel}: {line.strip()[:150]}")
        n = len(code_files)
        if bad_syntax or hard:
            rep.failed = True
            rep.problems += bad_syntax + hard
            rep.lines.append(f"✗ {len(bad_syntax)} syntax error(s), {len(hard)} serious lint finding(s) in the changed code")
            rep.lines += [f"    {p}" for p in (bad_syntax + hard)[:5]]
        else:
            rep.lines.append(f"✓ syntax OK in {n} changed file{'s' if n != 1 else ''}" + (f"; {len(soft)} lint note(s)" if soft else ""))
            rep.lines += [f"    {p}" for p in soft[:3]]
    base = root
    if code_files:                                                                    # the project the edited files belong to (not where atun was started)
        first = (root / code_files[0]).resolve()
        base = project_dir(first) or (root if first.is_relative_to(root.resolve()) else first.parent)    # outside this project: never its tests
    bare_cmd = detect_test_command(base)
    test_cmd = with_cd(sess, base, bare_cmd)
    needs_tests = any(not _outside_the_tested_code(f) for f in code_files)
    if code_files and not needs_tests:
        rep.lines.append("✓ tests not run: only documentation, examples or scripts changed (nothing the tests cover)")
    if code_files and needs_tests:
        seen = _tests_passed_after_last_edit(messages, bare_cmd)
        if seen is not None:
            rep.tests_ran, rep.tests_ok = True, seen
            rep.lines.append("✓ tests passed (run by the agent after its last change)" if seen else "✗ the last test run of the turn failed")
            if not seen:
                rep.failed = True
                rep.problems.append("the last test run in this turn failed")
        elif not test_cmd:
            rep.lines.append("! no test command detected: nothing was tested")
        elif sess.mode != "auto" and not _already_allowed(sess, test_cmd):
            rep.lines.append(f"! tests not run (they ask for approval in {sess.mode} mode); run /test or `{test_cmd}`")
        else:
            emit(f"(running the tests: `{bare_cmd}` -- this can take minutes; Ctrl+C skips them)")
            out = gated_run(sess, test_cmd)
            code = exit_code(out)
            rep.tests_ran = code is not None
            rep.tests_ok = (code == 0) if code is not None else None
            if code == 0:
                rep.lines.append(f"✓ tests passed (`{test_cmd}`)")
            elif code is None:
                rep.lines.append(f"! tests could not run: {out.splitlines()[0][:120] if out else 'blocked'}")
            else:
                tail = [l for l in out.splitlines() if l.strip()][-6:]
                names = [l.strip()[:160] for l in out.splitlines() if l.strip().startswith(("FAILED ", "ERROR "))][:6]      # pytest's list of failing tests
                rep.failed = True
                rep.problems.append(f"`{test_cmd}` exits {code}" + (":\nfailing: " + "\n         ".join(names) if names else ":\n" + "\n".join(tail)))
                rep.lines.append(f"✗ tests FAILED (`{test_cmd}`, exit {code})")
                rep.lines += [f"    {l[:150]}" for l in (names[:3] or tail[-3:])]
    if claims_pass and rep.tests_ok is not True:
        what = "the tests fail" if rep.tests_ok is False else "no passing test run was observed"
        rep.lines.append(f"✗ the answer says tests pass, but {what}")
        rep.failed = rep.failed or rep.tests_ok is False
    return rep


FEEDBACK = """The controller verified your changes and found problems:

{problems}

Fix them (read the files first), then say plainly what you changed in this fix. Your earlier report is shown to the user together with this answer, so do not repeat it. If a problem is expected or not yours, say so and why. Do not claim success unless the checks pass."""
