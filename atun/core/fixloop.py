"""Controller-driven debug loop: run -> (fail) model fixes -> re-run, until pass, blocked, or stuck."""
import re
import time
from typing import TYPE_CHECKING, Callable, Optional

from atun.core.prompts import FIX_PROMPT, NO_EDIT_NUDGE, NO_EDIT_NUDGE_2
from atun.runtime.session import Session
from atun.tools.shell import exit_code, gated_run


def failure_signature(output: str) -> str:
    """Stable fingerprint of a failure (timings/addresses removed) to detect 'no progress'."""
    lines = [re.sub(r"\d+(\.\d+)?\s*(s|ms)\b|0x[0-9a-f]+", "", l).strip() for l in output.splitlines() if l.strip()]
    return "\n".join(lines[-20:])


class FixLoopMixin:
    """Mixed into ProjectAgent; needs `self.sess` and `self.ask`."""

    if TYPE_CHECKING:
        sess: Session
        deadline: Optional[float]

        def ask(self, text: str, on_event: Optional[Callable[[str], None]] = None) -> str: ...

    def fix_loop(self, command: str, max_iters: int = 6, on_event: Optional[Callable[[str], None]] = None) -> dict:
        """Controller-driven debug loop: run -> (fail) agent fixes -> re-run ... until pass, blocked, or stuck.
        The loop, not the model, guarantees the tests are re-run after each change."""
        emit = on_event or (lambda m: None)
        prev, same, out = None, 0, ""
        for i in range(1, max_iters + 1):
            if self.deadline and time.time() > self.deadline:
                return {"success": False, "iterations": i - 1, "reason": "time limit reached", "output": out}
            emit(f"run {i}/{max_iters}: {command}")
            out = gated_run(self.sess, command)
            code = exit_code(out)
            if code == 0:
                emit("PASSED")
                return {"success": True, "iterations": i, "output": out}
            if code is None:  # denied / declined / plan mode / timeout
                return {"success": False, "iterations": i, "reason": out.splitlines()[0] if out else "blocked", "output": out}
            sig = failure_signature(out)
            same = same + 1 if sig == prev else 0
            prev = sig
            if same >= 2:
                return {"success": False, "iterations": i, "reason": "no progress: the same failure 3 times in a row",
                        "output": out}
            hint = ("The previous fix did NOT change the failure. Try a different approach and re-read the code "
                    "around the failing location. If you do not know the cause, use the web tool with the exact error message "
                    "(Stack Overflow / GitHub issues) before trying again.\n\n" if same else "")
            emit(f"failing (exit {code}); asking the model to fix...")
            edits_before = len(self.sess.edits)
            self.ask(FIX_PROMPT.format(i=i, n=max_iters, cmd=command, output=out[:3500], hint=hint), on_event=on_event)
            for nudge in (NO_EDIT_NUDGE, NO_EDIT_NUDGE_2):     # the model talked but changed nothing: insist, twice
                if len(self.sess.edits) != edits_before:
                    break
                emit("no file was changed; asking the model to act")
                self.ask(nudge, on_event=on_event)
        return {"success": False, "iterations": max_iters, "reason": "max iterations reached", "output": out}
