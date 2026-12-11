"""Product engineering controller: idea -> requirements (A) -> architecture and components (B) -> contracts and tests (C).

The MODEL thinks and writes; CODE decides when a phase is done. Every phase has a definition of done checked on the files, failures
go back to the model with the exact list of problems (a few rounds), and the user approves each phase before the next starts.
State is a small JSON file in the project, so a product can be continued in another session."""
import json
import math
import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from atun.core import product_prompts as P

PHASES = ["A", "B", "C"]
NAMES = {"A": "requirements", "B": "architecture", "C": "contracts"}
REQ_DIR = Path("docs/product")
VAGUE = re.compile(r"\b(fast|quick|quickly|user-friendly|intuitive|easy|easily|robust|scalable|seamless|efficient|modern)\b", re.I)


# ------------------------------------------------------------------ parsing helpers
def sections(text: str, level: int = 2) -> Dict[str, str]:
    """{heading: body} for headings of the given level."""
    marks = list(re.finditer(rf"^{'#' * level}\s+(.+?)\s*$", text, re.M))
    out: Dict[str, str] = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out[m.group(1).strip().lower()] = text[m.end():end]
    return out


def requirements(text: str) -> Dict[str, Tuple[str, List[str]]]:
    """{'R1': (title, [criteria])} from '### R1: title' blocks with an 'Acceptance criteria:' list."""
    out: Dict[str, Tuple[str, List[str]]] = {}
    marks = list(re.finditer(r"^###\s+(R\d+)\s*[:\-–]\s*(.+?)\s*$", text, re.M))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        body = text[m.end():end]
        body = re.split(r"^##\s", body, maxsplit=1, flags=re.M)[0]
        crit = [b.strip() for b in re.findall(r"^\s*[-*]\s+(\S.*)$", body, re.M)]
        out[m.group(1)] = (m.group(2), crit)
    return out


def table_rows(text: str) -> Tuple[List[str], List[List[str]]]:
    """(lower-cased header cells, rows) of the first markdown table in `text`."""
    lines = [l.strip() for l in text.splitlines() if l.strip().startswith("|")]
    if len(lines) < 2:
        return [], []
    cells = lambda l: [c.strip() for c in l.strip().strip("|").split("|")]  # noqa: E731
    head = [c.lower() for c in cells(lines[0])]
    rows = [cells(l) for l in lines[1:] if not re.fullmatch(r"[\s|:\-]+", l)]
    return head, rows


def components(root: Path) -> List[Dict[str, str]]:
    f = root / REQ_DIR / "ARCHITECTURE.md"
    if not f.exists():
        return []
    body = sections(f.read_text()).get("components", "")
    head, rows = table_rows(body)
    return [dict(zip(head, r, strict=False)) for r in rows if len(r) >= len(head)]


# ------------------------------------------------------------------ phase checks (pure functions of the files)
def check_a(root: Path) -> List[str]:
    f = root / REQ_DIR / "REQUIREMENTS.md"
    if not f.exists():
        return [f"{REQ_DIR}/REQUIREMENTS.md does not exist"]
    text = f.read_text()
    secs = sections(text)
    problems = [f"missing section '## {s.title()}'" for s in ("users", "goals", "scope", "non-goals", "requirements") if s not in secs]
    reqs = requirements(text)
    if len(reqs) < 3:
        problems.append(f"only {len(reqs)} requirement(s) found; need at least 3 written as '### R1: title' (use exactly that heading format)")
    expected = [f"R{i}" for i in range(1, len(reqs) + 1)]
    if list(reqs) != expected and reqs:
        problems.append(f"requirement numbers must run R1..R{len(reqs)} without gaps or repeats (found {', '.join(reqs)})")
    for rid, (title, crit) in reqs.items():
        if not crit:
            problems.append(f"{rid} ({title}) has no acceptance criteria: add an 'Acceptance criteria:' list of testable statements")
        for c in crit:
            if VAGUE.search(c) and not re.search(r"\d", c):
                problems.append(f"{rid}: criterion not testable (vague word, no number): {c[:90]!r}")
    oq = secs.get("open questions", "").strip()
    if oq and not re.fullmatch(r"[-*\s]*(none\.?|no open questions\.?|n/a)?\s*", oq, re.I):
        problems.append("'Open questions' still has entries: ask the user (ask_user) and record the answers, then write 'None'")
    elif not oq:
        problems.append("missing section '## Open questions' (write 'None' when everything is answered)")
    return problems


def check_b(root: Path) -> List[str]:
    f = root / REQ_DIR / "ARCHITECTURE.md"
    if not f.exists():
        return [f"{REQ_DIR}/ARCHITECTURE.md does not exist"]
    problems: List[str] = []
    secs = sections(f.read_text())
    for s in ("context", "components", "non-functional design", "decisions"):
        if s not in secs:
            problems.append(f"missing section '## {s.title()}'")
    comps = components(root)
    need = ["component", "responsibility", "interfaces", "data", "technology", "requirements", "path"]
    head, _ = table_rows(secs.get("components", ""))
    if [c for c in need if c not in head]:
        problems.append(f"the Components table needs the columns: {' | '.join(need)} (missing: {', '.join(c for c in need if c not in head)})")
    elif not 2 <= len(comps) <= 12:
        problems.append(f"{len(comps)} components; define between 2 and 12")
    reqs = list(requirements((root / REQ_DIR / "REQUIREMENTS.md").read_text())) if (root / REQ_DIR / "REQUIREMENTS.md").exists() else []
    covered = set()
    for c in comps:
        for key in need[:-1] + ["path"]:
            if not c.get(key, "").strip():
                problems.append(f"component {c.get('component', '?')!r}: empty cell '{key}'")
        ids = set(re.findall(r"R\d+", c.get("requirements", "")))
        covered |= ids
        if not ids:
            problems.append(f"component {c.get('component', '?')!r} serves no requirement (fill the Requirements cell)")
    for r in reqs:
        if r not in covered:
            problems.append(f"requirement {r} is not served by any component")
    for r in sorted(covered - set(reqs)):
        problems.append(f"the table mentions {r}, which is not in REQUIREMENTS.md")
    adrs = sorted((root / "docs" / "adr").glob("*.md")) if (root / "docs" / "adr").exists() else []
    if not adrs:
        problems.append("no ADR found: write docs/adr/0001-<slug>.md for each important decision")
    for a in adrs:
        low = a.read_text().lower()
        miss = [w for w in ("status", "context", "decision", "consequences") if w not in low]
        if miss:
            problems.append(f"{a.name}: missing section(s) {', '.join(miss)}")
    problems += _check_diagrams(root, len(comps))
    return problems


def _check_diagrams(root: Path, n_components: int) -> List[str]:
    d = root / REQ_DIR / "diagrams"
    specs = sorted(d.glob("*.json")) if d.exists() else []
    if not specs:
        return ["no diagram: write docs/product/diagrams/<name>.json and render it with the diagram tool to the same name with .svg"]
    out: List[str] = []
    from atun.tools.diagrams.render import render_diagram
    best = 0
    for sp in specs:
        try:
            spec = json.loads(sp.read_text())
            _svg, nodes, _g, _r, _c, _notes, stats = render_diagram(spec, None)
        except Exception as e:
            out.append(f"{sp.name}: does not render ({str(e)[:100]})")
            continue
        best = max(best, len(nodes))
        if stats["overlaps"]:
            out.append(f"{sp.name}: boxes overlap")
        if not (sp.with_suffix(".svg").exists() or sp.with_suffix(".png").exists()):
            out.append(f"{sp.name}: the picture {sp.stem}.svg was not rendered next to the spec")
    if n_components and best < max(3, math.ceil(n_components / 2)):
        out.append(f"the diagram shows {best} nodes but there are {n_components} components; draw the components")
    return out


def check_c(root: Path, run_tests: Optional[Callable[[], Tuple[int, str]]] = None, syntax: Optional[Callable[[Path], str]] = None) -> List[str]:
    problems: List[str] = []
    comps = components(root)
    if not comps:
        return ["no components found: phase B must be complete first"]
    for c in comps:
        p = root / c.get("path", "").strip().strip("`")
        if not c.get("path", "").strip() or not p.exists():
            problems.append(f"component {c.get('component', '?')!r}: path {c.get('path', '')!r} does not exist")
            continue
        files = [p] if p.is_file() else [x for x in p.rglob("*") if x.is_file() and x.suffix in (".py", ".js", ".ts", ".go", ".rs", ".java", ".c", ".cpp", ".pl", ".rb", ".sh")]
        if not files:
            problems.append(f"component {c.get('component', '?')!r}: {c['path']} has no source files (write its interface)")
        if syntax:
            for f in files[:25]:
                verdict = syntax(f)
                if verdict.startswith("SYNTAX ERROR"):
                    problems.append(f"{f.relative_to(root)}: {verdict.splitlines()[0][:120]}")
    tf = root / REQ_DIR / "TRACEABILITY.md"
    reqs = list(requirements((root / REQ_DIR / "REQUIREMENTS.md").read_text())) if (root / REQ_DIR / "REQUIREMENTS.md").exists() else []
    if not tf.exists():
        problems.append(f"{REQ_DIR}/TRACEABILITY.md does not exist")
    else:
        _head, rows = table_rows(tf.read_text())
        mapped: Dict[str, List[str]] = {}
        for r in rows:
            if len(r) >= 2 and re.fullmatch(r"R\d+", r[0].strip()):
                mapped.setdefault(r[0].strip(), []).append(r[1].strip().strip("`"))
        for rid in reqs:
            tests = mapped.get(rid, [])
            if not tests:
                problems.append(f"requirement {rid} has no test in TRACEABILITY.md")
            for t in tests:
                path, _, name = t.partition("::")
                tp = root / path
                if not tp.is_file():
                    problems.append(f"{rid}: test file {path!r} does not exist")
                elif name and name not in tp.read_text():
                    problems.append(f"{rid}: test {name!r} not found in {path}")
    if run_tests is not None and not problems:
        code, out = run_tests()
        if code != 0:
            tail = "\n".join(out.strip().splitlines()[-8:])
            problems.append(f"the project's test command exits {code} (stubs must be skipped, not failing or erroring):\n{tail}")
    return problems


CHECKS = {"A": check_a, "B": check_b, "C": check_c}


# ------------------------------------------------------------------ the controller
class Product:
    MAX_ROUNDS = 3

    def __init__(self, agent, sess, emit: Callable[[str], None] = lambda m: None, run_tests=None, syntax=None):
        self.agent, self.sess, self.emit = agent, sess, emit
        self.root = Path(sess.root)
        self.file = self.root / REQ_DIR / "state.json"
        self.run_tests, self.syntax = run_tests, syntax

    # state --------------------------------------------------------------------------
    def load(self) -> Optional[dict]:
        try:
            return json.loads(self.file.read_text())
        except (OSError, ValueError):
            return None

    def save(self, state: dict) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(json.dumps(state, indent=1))

    def start(self, idea: str) -> dict:
        state = {"idea": idea.strip(), "phase": "A", "done": [], "approved": [], "created": time.strftime("%Y-%m-%d %H:%M")}
        self.save(state)
        return state

    def status(self) -> str:
        s = self.load()
        if not s:
            return "no product started here: /product <idea>"
        rows = []
        for ph in PHASES:
            mark = "done" if ph in s["done"] else ("next" if ph == s["phase"] else "")
            probs = CHECKS[ph](self.root) if ph in s["done"] or ph == s["phase"] else None
            note = "" if probs is None else (" (checks pass)" if not probs else f" ({len(probs)} problem(s))")
            rows.append(f"  {ph}. {NAMES[ph]:<13} {mark}{note}")
        return f"product: {s['idea']}\n" + "\n".join(rows) + ("\n  all phases complete" if s["phase"] == "done" else "")

    # running a phase ------------------------------------------------------------------
    def check(self, phase: str) -> List[str]:
        if phase == "C":
            return check_c(self.root, self.run_tests, self.syntax)
        return CHECKS[phase](self.root)

    def run(self, phase: Optional[str] = None) -> dict:
        """Run the current (or the given) phase until its checks pass or the rounds run out. Returns {phase, ok, problems, rounds}."""
        s = self.load()
        if not s:
            raise ValueError("no product started: /product <idea>")
        phase = phase or s["phase"]
        if phase == "done":
            return {"phase": "done", "ok": True, "problems": [], "rounds": 0}
        if phase != "A" and "A" not in s["approved"] and PHASES.index(phase) > 0:
            prev = PHASES[PHASES.index(phase) - 1]
            if prev not in s["approved"]:
                raise ValueError(f"phase {prev} ({NAMES[prev]}) must be approved first: review the files, then /product approve")
        prompt = {"A": P.PHASE_A, "B": P.PHASE_B, "C": P.PHASE_C}[phase].format(idea=s["idea"])
        if hasattr(self.agent, "reset"):
            self.agent.reset()                          # phases hand over through FILES, not chat history: a small context for every phase
        before = dict(getattr(self.agent, "usage", {}) or {})
        problems: List[str] = []
        rounds = 0
        for rounds in range(1, self.MAX_ROUNDS + 1):
            self.emit(f"phase {phase} ({NAMES[phase]}): round {rounds}")
            self.agent.ask(prompt if rounds == 1 else P.FIX.format(phase_name=NAMES[phase], problems="\n".join("- " + p for p in problems)),
                           on_event=self.emit)
            problems = self.check(phase)
            if not problems:
                break
        ok = not problems
        s = self.load() or s
        if ok:
            if phase not in s["done"]:
                s["done"].append(phase)
        self.save(s)
        after = dict(getattr(self.agent, "usage", {}) or {})
        spent = {k: after.get(k, 0) - before.get(k, 0) for k in ("calls", "input", "output")}
        return {"phase": phase, "ok": ok, "problems": problems, "rounds": rounds, "usage": spent}

    def approve(self) -> str:
        """The user reviewed the current phase's files: unlock the next one."""
        s = self.load()
        if not s:
            raise ValueError("no product started")
        ph = s["phase"]
        if ph == "done":
            return "all phases are complete"
        if ph not in s["done"]:
            raise ValueError(f"phase {ph} is not complete: its checks have not passed yet (/product next)")
        problems = self.check(ph)
        if problems:
            raise ValueError("the files changed and no longer pass: " + "; ".join(problems[:3]))
        s["approved"].append(ph)
        nxt = PHASES.index(ph) + 1
        s["phase"] = PHASES[nxt] if nxt < len(PHASES) else "done"
        self.save(s)
        return f"phase {ph} approved; next: {s['phase']}" if s["phase"] != "done" else f"phase {ph} approved; phases A-C are complete"

    def redo(self, phase: str) -> None:
        s = self.load()
        if not s or phase not in PHASES:
            raise ValueError("usage: /product redo A|B|C")
        idx = PHASES.index(phase)
        s["phase"] = phase
        s["done"] = [p for p in s["done"] if PHASES.index(p) < idx]
        s["approved"] = [p for p in s["approved"] if PHASES.index(p) < idx]
        self.save(s)
