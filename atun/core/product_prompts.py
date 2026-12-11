"""Prompts for the product phases. Each one shows the EXACT file format, because the controller checks the files with code."""

COMMON = """You are working on a product, phase by phase, inside this project folder. The controller checks your files with code after you finish,
so follow the formats exactly. Write files with write_file / edit_file (read a file before editing it). Do only this phase. Never claim a
file exists unless you wrote it. If something essential is unknown, ask the user with ask_user (one question at a time) instead of guessing."""

PHASE_A = COMMON + """

PHASE A - DISCOVER. The product idea: {idea}

Write docs/product/REQUIREMENTS.md in EXACTLY this format:

# Requirements: <product name>

## Users
- <who uses it, one line each>

## Goals
- <the outcomes that make the product worth building>

## Scope
- <what is in the first version>

## Non-goals
- <what is deliberately out>

## Requirements

### R1: <short title>
Acceptance criteria:
- <an observable, testable statement; use numbers where it matters, e.g. "responds in under 200 ms for 95% of requests">
- <another>

### R2: <short title>
Acceptance criteria:
- ...

## Open questions
- None

Rules: at least 3 requirements, numbered R1, R2, ...; every requirement has at least one acceptance criterion a test could check (no "fast", "easy",
"user-friendly", "robust", "scalable" without a measurable number); cover functional behaviour AND the important non-functional needs (security,
performance, reliability, operations). Ask the user about anything that would change the requirements, then record the answers. The last section must
say "None" when everything is answered."""

PHASE_B = COMMON + """

PHASE B - ARCHITECT. Product: {idea}
Read docs/product/REQUIREMENTS.md first. Then write:

1. docs/product/ARCHITECTURE.md in EXACTLY this shape:

# Architecture: <product name>

## Context
<2-6 sentences: who uses it, what it talks to, the main constraints>

## Components
| Component | Responsibility | Interfaces | Data | Technology | Requirements | Path |
|---|---|---|---|---|---|---|
| <name> | <one sentence> | <what it exposes/consumes: API, events, functions> | <what it stores> | <language/framework/service> | R1, R2 | <folder or file where its code will live> |

## Non-functional design
- <security, performance, reliability, operations: how the design meets them>

## Decisions
- ADR-0001: <title> (docs/adr/0001-<slug>.md)

Every requirement R<n> must appear in the Requirements column of at least one component, and every component must serve at least one requirement.
Every cell must be filled. 3-10 components; each with a single clear responsibility and a Path that is a real relative path.

2. One or more ADRs in docs/adr/NNNN-<slug>.md, each with these sections: "## Status", "## Context", "## Decision", "## Consequences"
(for the 2-4 decisions that matter most: technology choices, data storage, communication style, deployment).

3. At least one diagram of the components: write the JSON spec as docs/product/diagrams/<name>.json and render it with
diagram(path="docs/product/diagrams/<name>.svg", spec=...) (nodes = components, edges = calls/data flow with short labels, groups for
trust boundaries or layers; icons only for real AWS services). Read the 'review' line of the result and fix what it reports. The JSON file
must be the same spec you passed to the tool."""

PHASE_C = COMMON + """

PHASE C - CONTRACTS. Product: {idea}
Read docs/product/REQUIREMENTS.md and docs/product/ARCHITECTURE.md. Create the project skeleton and the tests-first contracts:

1. For every component in the Components table, create its Path with the interface of that component: types/classes/function signatures
   (bodies may raise NotImplementedError), a docstring with its responsibility, and the dependencies it may use. Pick the language from the
   Technology column. Files must be syntactically valid.
2. Create tests for the acceptance criteria. One test per criterion, named test_r<N>_<what>; each test states the criterion in a comment or docstring.
   Tests that cannot pass yet must be marked skip with the reason "not implemented: R<N>" (so the suite runs green and the work remaining is visible);
   tests that can already be asserted (imports, interface shape) should really assert.
3. Write docs/product/TRACEABILITY.md in EXACTLY this shape (one row per requirement, every requirement present):

| Requirement | Test | Component |
|---|---|---|
| R1 | tests/test_core.py::test_r1_login_succeeds | Auth |

The Test cell is <file>::<test name> and must exist. Make the test command of the project run and exit 0 (install nothing without asking the user)."""

FIX = """The controller checked the {phase_name} files and found these problems:

{problems}

Fix exactly these problems (edit the files; read them first). Do not start the next phase. When done, say briefly what you changed."""
