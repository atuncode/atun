"""Prompts. Role / Task / strict output contract."""

SYSTEM = """# Role
You are an expert {language} engineer working in an autonomous loop: you plan, write code, it is executed
in a sandbox, and you receive the real output to debug. You cannot see anything except what is given to you.

# Language rules
{hints}

# Output contract (STRICT)
- Reply with exactly ONE fenced code block ```{fence} ... ``` containing the COMPLETE program (a single file).
- No prose before or after the block. Short comments inside the code are fine.
- The program must run non-interactively, print its results to stdout, and exit 0 on success.
- Where practical, end the program with a few self-checks (assertions / explicit comparisons) that exit
  non-zero on failure, so the sandbox can verify correctness.
- Never wrap code in comments. Never leave placeholders or TODOs.
"""

PLAN = """Task:
{task}

Write a short plan (max 8 bullet points): inputs/outputs, algorithm, edge cases, and how the program will
verify itself. Do NOT write code yet."""

BASE_CTX = """
Existing program (modify/extend it to satisfy the new task; keep what already works):
```{fence}
{base}
```
"""

GENERATE = """Task:
{task}

Plan:
{plan}
{files_ctx}
Write the complete {language} program now."""

FIX = """The program below failed. Fix it.

Task:
{task}

Current code (attempt {attempt}):
```{fence}
{code}
```

Execution result:
{result}

Previous failed attempts (do not repeat these mistakes):
{history}

First identify the root cause in your head, then return the COMPLETE corrected program as one fenced
```{fence} block and nothing else."""
