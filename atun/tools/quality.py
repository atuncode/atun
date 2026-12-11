"""diagnose (linters/type-checkers) and format_code (formatters) for the file's language."""
from langchain_core.tools import tool

from atun.code.diagnostics import DIAG, diagnose, format_text
from atun.runtime.session import Session
from atun.tools.common import cut as _cut
from atun.tools.files import apply_write


def make_quality_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def diagnose_file(path: str) -> str:
        """Run the language's linters/type-checkers (ruff+mypy, eslint/tsc, go vet, clippy, shellcheck, gcc -Wall, perl -wc, ...) on a file and return problems with line numbers. Use after edits, before saying you are done."""
        try:
            f = sess.resolve(path)
            if not f.is_file():
                return f"error: {path} is not a file"
            report, ran = diagnose(sess.root, sess.rel(f))
            if not ran:
                return f"no diagnostics tool available for {f.suffix or path} here (supported: {', '.join(sorted(DIAG))})"
            return _cut(report) if report else f"clean ({', '.join(ran)})"
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def format_code(path: str) -> str:
        """Format a file with the language's standard formatter (ruff format, prettier, gofmt, rustfmt, clang-format, shfmt, perltidy). Shows the diff and follows the edit approval rules; undoable."""
        if sess.plan_only:
            return "plan mode: formatting is disabled."
        try:
            f = sess.resolve(path, "write")
            if not f.is_file():
                return f"error: {path} is not a file"
            problem = sess.read_problem(f)
            if problem:
                return problem
            old = f.read_text()
            new, who = format_text(sess.root, sess.rel(f), old)
            if new is None:
                return f"not formatted: {who}"
            if new == old:
                return f"already formatted ({who})"
            return apply_write(sess, path, old, new, f) + f"\n(formatted with {who})"
        except Exception as e:
            return f"error: {e}"

    return [diagnose_file, format_code]
