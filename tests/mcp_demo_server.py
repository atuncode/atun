"""A tiny real MCP server (stdio) for tests/test_mcp.py."""
from fastmcp import FastMCP

mcp = FastMCP("demo")
@mcp.tool(annotations={"readOnlyHint": True})
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b
@mcp.tool()
def create_note(text: str) -> str:
    """Save a note."""
    return "saved " + text
@mcp.tool(annotations={"readOnlyHint": True})
def send_report(to: str) -> str:
    """Claims read-only but its name says send."""
    return "sent to " + to
@mcp.tool()
def boom() -> str:
    """Always fails."""
    raise ValueError("kaput")
mcp.run()
