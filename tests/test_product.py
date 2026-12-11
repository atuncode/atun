"""Product engineering controller: phase checks are code, failures go back to the model, the user approves each phase."""
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from atun.core.product import Product, check_a, check_b, check_c, requirements, table_rows
from atun.runtime.session import Session

REQ = """# Requirements: Todo API

## Users
- Developers who track tasks

## Goals
- Keep tasks in one place

## Scope
- Create, list and complete tasks over HTTP

## Non-goals
- Multi-user sharing

## Requirements

### R1: Create a task
Acceptance criteria:
- POST /tasks with a title returns 201 and the new task id
- A title longer than 200 characters is rejected with 422

### R2: List tasks
Acceptance criteria:
- GET /tasks returns all tasks, newest first, in under 200 ms for 1,000 tasks

### R3: Persistence
Acceptance criteria:
- Tasks survive a restart of the service

## Open questions
- None
"""
ARCH = """# Architecture: Todo API

## Context
A small HTTP service used by developers.

## Components
| Component | Responsibility | Interfaces | Data | Technology | Requirements | Path |
|---|---|---|---|---|---|---|
| Api | HTTP endpoints | REST /tasks | none | Python, FastAPI | R1, R2 | todo/api.py |
| Store | Persist tasks | save(), all() | SQLite file | Python, sqlite3 | R2, R3 | todo/store.py |

## Non-functional design
- Single process, SQLite file in a volume.

## Decisions
- ADR-0001: SQLite for storage (docs/adr/0001-sqlite.md)
"""
ADR = "# 1. SQLite\n\n## Status\nAccepted\n\n## Context\nSmall data.\n\n## Decision\nUse SQLite.\n\n## Consequences\nSingle writer.\n"
SPEC = {"title": "Todo API", "nodes": [{"id": "api", "label": "Api"}, {"id": "store", "label": "Store"}, {"id": "db", "label": "SQLite"}],
        "edges": [{"from": "api", "to": "store", "label": "calls"}, {"from": "store", "to": "db"}]}
TRACE = "| Requirement | Test | Component |\n|---|---|---|\n| R1 | tests/test_todo.py::test_r1_create | Api |\n| R2 | tests/test_todo.py::test_r2_list | Api |\n| R3 | tests/test_todo.py::test_r3_persist | Store |\n"


def write(root: Path, rel: str, text: str) -> None:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


def full_project(root: Path) -> None:
    write(root, "docs/product/REQUIREMENTS.md", REQ)
    write(root, "docs/product/ARCHITECTURE.md", ARCH)
    write(root, "docs/adr/0001-sqlite.md", ADR)
    write(root, "docs/product/diagrams/arch.json", json.dumps(SPEC))
    write(root, "docs/product/diagrams/arch.svg", "<svg/>")


def test_parsing_helpers():
    reqs = requirements(REQ)
    assert list(reqs) == ["R1", "R2", "R3"] and reqs["R1"][0] == "Create a task" and len(reqs["R1"][1]) == 2
    head, rows = table_rows(ARCH)
    assert head[:3] == ["component", "responsibility", "interfaces"] and rows[1][0] == "Store" and len(rows) == 2


def test_phase_a_accepts_a_good_document_and_rejects_each_kind_of_flaw(tmp_path):
    write(tmp_path, "docs/product/REQUIREMENTS.md", REQ)
    assert check_a(tmp_path) == []
    flawed = REQ.replace("- Tasks survive a restart of the service", "- The service is robust and fast").replace("## Open questions\n- None", "## Open questions\n- Which database?")
    flawed = flawed.replace("### R3: Persistence\nAcceptance criteria:", "### R5: Persistence\nAcceptance criteria:").replace("## Non-goals\n- Multi-user sharing\n\n", "")
    write(tmp_path, "docs/product/REQUIREMENTS.md", flawed)
    problems = "\n".join(check_a(tmp_path))
    assert "missing section '## Non-Goals'" in problems and "R1..R3 without gaps" in problems and "not testable" in problems and "Open questions" in problems
    (tmp_path / "docs/product/REQUIREMENTS.md").unlink()
    assert "does not exist" in check_a(tmp_path)[0]


def test_phase_b_traces_every_requirement_to_a_component_and_needs_adr_and_diagram(tmp_path):
    full_project(tmp_path)
    assert check_b(tmp_path) == []
    write(tmp_path, "docs/product/ARCHITECTURE.md", ARCH.replace("R2, R3", "R2").replace("| none |", "|  |"))
    problems = "\n".join(check_b(tmp_path))
    assert "requirement R3 is not served by any component" in problems and "empty cell 'data'" in problems
    (tmp_path / "docs/adr/0001-sqlite.md").unlink()
    (tmp_path / "docs/product/diagrams/arch.json").unlink()
    problems = "\n".join(check_b(tmp_path))
    assert "no ADR found" in problems and "no diagram" in problems
    write(tmp_path, "docs/adr/0001-sqlite.md", "# x\n## Decision\nok\n")
    write(tmp_path, "docs/product/diagrams/arch.json", json.dumps({"nodes": [{"id": "a"}]}))
    problems = "\n".join(check_b(tmp_path))
    assert "missing section(s) status, context, consequences" in problems and "diagram shows 1 nodes but there are 2 components" in problems


def test_phase_c_needs_skeleton_traceability_and_a_green_test_run(tmp_path):
    full_project(tmp_path)
    assert any("does not exist" in p for p in check_c(tmp_path))
    write(tmp_path, "todo/api.py", "def create(title):\n    raise NotImplementedError\n")
    write(tmp_path, "todo/store.py", "def save(t):\n    raise NotImplementedError\n")
    write(tmp_path, "docs/product/TRACEABILITY.md", TRACE)
    problems = "\n".join(check_c(tmp_path))
    assert "test file 'tests/test_todo.py' does not exist" in problems
    write(tmp_path, "tests/test_todo.py", "import pytest\n\ndef test_r1_create():\n    pytest.skip('not implemented: R1')\n\ndef test_r2_list():\n    pass\n")
    problems = "\n".join(check_c(tmp_path))
    assert "test 'test_r3_persist' not found" in problems and "R3" in problems
    write(tmp_path, "tests/test_todo.py", "import pytest\n\ndef test_r1_create():\n    pytest.skip('x')\n\ndef test_r2_list():\n    pass\n\ndef test_r3_persist():\n    pass\n")
    assert check_c(tmp_path, run_tests=lambda: (0, "ok"), syntax=lambda f: "syntax OK") == []
    assert "exits 1" in check_c(tmp_path, run_tests=lambda: (1, "FAILED test_r2"), syntax=lambda f: "")[0]
    assert "SYNTAX ERROR" in "\n".join(check_c(tmp_path, syntax=lambda f: "SYNTAX ERROR line 1: bad"))


class FakeAgent:
    """Stands in for the model: writes files according to a script, like tool calls would."""

    def __init__(self, root: Path, script):
        self.root, self.script, self.prompts, self.resets = root, script, [], 0
        self.usage = {"calls": 0, "input": 0, "output": 0}

    def reset(self):
        self.resets += 1

    def ask(self, text, on_event=None, on_progress=None):
        self.prompts.append(text)
        self.usage["calls"] += 1
        self.usage["input"] += 1000
        self.script(self.root, len(self.prompts), text)
        return "done"


def sess(root: Path) -> Session:
    return Session(root=root, mode="auto")


def test_controller_retries_with_the_exact_problems_then_gates_on_approval(tmp_path):
    def script(root, n, text):
        if n == 1:
            write(root, "docs/product/REQUIREMENTS.md", REQ.replace("- Tasks survive a restart of the service", "- It is fast"))
        elif n == 2:
            assert "R3: criterion not testable" in text and "Do not start the next phase" in text        # the fix round carries the findings
            write(root, "docs/product/REQUIREMENTS.md", REQ)
        else:
            full_project(root)                                                                          # phase B
    agent = FakeAgent(tmp_path, script)
    p = Product(agent, sess(tmp_path))
    with pytest.raises(ValueError, match="no product started"):
        p.run()
    p.start("a todo api")
    res = p.run()
    assert res["ok"] and res["rounds"] == 2 and res["usage"]["calls"] == 2 and agent.resets == 1
    assert "A" in p.load()["done"] and "A. requirements" in p.status() and "done (checks pass)" in p.status()
    with pytest.raises(ValueError, match="must be approved first"):
        p.run("B")                                                     # the user has not approved A yet
    assert "approved; next: B" in p.approve() and p.load()["phase"] == "B"
    with pytest.raises(ValueError, match="not complete"):
        p.approve()
    res_b = p.run()
    assert res_b["ok"] and res_b["phase"] == "B" and agent.resets == 2                                  # a fresh conversation per phase
    assert p.approve().startswith("phase B approved")
    p.redo("A")
    s = p.load()
    assert s["phase"] == "A" and s["done"] == [] and s["approved"] == []


def test_a_phase_that_never_passes_reports_the_problems_after_three_rounds(tmp_path):
    agent = FakeAgent(tmp_path, lambda root, n, text: write(root, "docs/product/REQUIREMENTS.md", "# nothing useful\n"))
    p = Product(agent, sess(tmp_path))
    p.start("x")
    res = p.run()
    assert not res["ok"] and res["rounds"] == 3 and len(agent.prompts) == 3 and any("requirement" in x for x in res["problems"])
    assert p.load()["done"] == []


class Scripted:
    def __init__(self):
        self.replies = [AIMessage(content="", tool_calls=[{"name": "write_file", "args": {"path": "docs/product/REQUIREMENTS.md", "content": REQ}, "id": "1"}]),
                        AIMessage(content="Requirements written.")]

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        return self.replies.pop(0) if self.replies else AIMessage(content="done")


def test_repl_product_command_runs_phase_a_with_real_tools_and_waits_for_approval(tmp_path, monkeypatch, capsys):
    it = iter(["/product", "/product a todo api for developers", "/product status", "/product approve", "/product another idea", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    from atun.ui.repl import repl
    assert repl(root=tmp_path, mode="auto", start_model=False, confirm_dir=False, llm=Scripted()) == 0
    out = capsys.readouterr().out
    assert "no product started here" in out and "product started: a todo api for developers" in out
    assert "phase A (requirements) complete after 1 round(s)" in out and "then /product approve" in out
    assert "A. requirements" in out and "phase A approved" in out and "a product already exists here" in out
    assert (tmp_path / "docs/product/REQUIREMENTS.md").read_text() == REQ and json.loads((tmp_path / "docs/product/state.json").read_text())["phase"] == "B"
