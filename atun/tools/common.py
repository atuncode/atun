"""Helpers shared by the tool modules."""
import re
import traceback
from pathlib import Path

MAX_TOOL_CHARS = 6000
LINENO_PREFIX = re.compile(r"^\s*\d+\t", re.M)


def cut(text: str, limit: int = MAX_TOOL_CHARS) -> str:
    """Keep the head and tail of long output, with a marker in the middle."""
    if len(text) <= limit:
        return text
    h = limit // 2
    return text[:h] + f"\n...[{len(text) - limit} chars cut]...\n" + text[-h:]


def tool_error(e: BaseException, tool: str = "") -> str:
    """A tool crashed with a Python error: say WHAT and WHERE (the innermost atun frame), and that the model should change its input or
    do the job another way, so the failure is something to iterate on instead of a dead end."""
    frames = [f for f in traceback.extract_tb(e.__traceback__) if "atun" in Path(f.filename).parts or "/atun/" in f.filename]
    where = ""
    if frames:
        f = frames[-1]
        where = f" [in {'/'.join(Path(f.filename).parts[-3:])}:{f.lineno} {f.name}()]"
    msg = f"error: {type(e).__name__}: {str(e)[:300]}{where}"
    if isinstance(e, ModuleNotFoundError):
        return msg + f" The library '{getattr(e, 'name', '') or '?'}' is missing: run `atun setup`, or use run_code to pip install it and retry."
    if isinstance(e, (IndexError, KeyError, TypeError, ValueError, AttributeError, UnboundLocalError)):
        msg += (f" This is a failure inside the {tool or 'tool'}, probably triggered by the shape of the input: simplify or fix that part and "
                f"call it again, or do the job with run_code (a Python script) instead.")
    return msg


def arg_error(tool, args: dict, e: BaseException) -> str:
    """For a call whose ARGUMENTS were wrong (a pydantic validation error): what was wrong and the exact parameters the tool takes, so a small model
    fixes `filename=` -> `path=` in one step. '' when the error is something else."""
    try:
        from pydantic import ValidationError
    except ImportError:
        return ""
    if not isinstance(e, ValidationError):
        return ""
    schema = tool.args_schema if isinstance(tool.args_schema, dict) else tool.args_schema.model_json_schema()
    props = list((schema.get("properties") or {}).keys())
    required = list(schema.get("required") or [])
    problems = []
    for err in e.errors()[:4]:
        loc = ".".join(str(x) for x in err.get("loc", ())) or "?"
        problems.append(f"{loc}: {'missing (required)' if err.get('type') == 'missing' else str(err.get('msg', 'invalid'))[:80]}")
    unknown = [a for a in args if a not in props]
    takes = ", ".join(f"{p}{' (required)' if p in required else ''}" for p in props)
    return (f"error: wrong arguments for {tool.name}: {'; '.join(problems)}."
            + (f" Not parameters of this tool: {', '.join(unknown)}." if unknown else "")
            + f" {tool.name} takes: {takes}. Call it again with exactly those names.")


def read_denied_rel(sess, rel: str) -> bool:
    return sess.policy.decide("Read", rel, str(sess.root / rel)) == "deny"


def read_denied(sess, f: Path) -> bool:
    try:
        return read_denied_rel(sess, sess.rel(f))
    except ValueError:
        return False
