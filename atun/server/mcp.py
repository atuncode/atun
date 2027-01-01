"""MCP server (FastMCP). Run: atun serve"""
from pathlib import Path

from fastmcp import FastMCP

from atun.core.agent import ProjectAgent
from atun.core.script import run_code as _run_code
from atun.core.script import run_task
from atun.runtime.session import Session

mcp = FastMCP("atun")


@mcp.tool()
def generate_and_run(task: str, language: str = "python", max_attempts: int = 4, stdin: str = "") -> dict:
    """Plan, write, execute and self-debug a program (python or perl) with the local model."""
    return run_task(task, language, max_attempts, stdin)


@mcp.tool()
def run_code(code: str, language: str = "python", stdin: str = "") -> dict:
    """Execute code (python or perl) in the sandbox and return stdout/stderr/exit code."""
    return _run_code(code, language, stdin)


@mcp.tool()
def project_agent(task: str, root: str, plan_only: bool = True, allow_mutating: bool = False) -> str:
    """Run the coding agent on a project directory. Defaults to read-only analysis/proposal; set plan_only=false
    to let it edit files and run safe commands. Mutating shell/cloud commands are denied unless allow_mutating."""
    sess = Session(root=Path(root).expanduser().resolve(), plan_only=plan_only, allow_mutating=allow_mutating)
    return ProjectAgent(sess).ask(task, typed=task)


def main():
    mcp.run()  # stdio


if __name__ == "__main__":
    main()
