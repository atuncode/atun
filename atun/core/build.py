"""Whole-project builds: the model plans an ordered task list, a controller executes it task by task with tests."""
from typing import TYPE_CHECKING, Callable, List, Optional

from atun.core.prompts import PLAN_PROMPT, TASK_PROMPT
from atun.runtime.session import Session


class BuildMixin:
    """Mixed into ProjectAgent; needs `self.sess`, `self.ask` and `self.fix_loop`."""

    if TYPE_CHECKING:
        sess: Session

        def ask(self, text: str, on_event: Optional[Callable[[str], None]] = None) -> str: ...

        def fix_loop(self, command: str, max_iters: int = 6, on_event: Optional[Callable[[str], None]] = None) -> dict: ...

    def plan_build(self, spec: str, on_event: Optional[Callable[[str], None]] = None) -> List[dict]:
        """Phase 1: the model explores, writes ATUN.md and an ordered task list (sess.todos). Nothing else is built."""
        self.sess.todos.clear()
        self.ask(PLAN_PROMPT.format(spec=spec), on_event=on_event)
        return self.sess.todos

    def run_build(self, spec: str, on_event: Optional[Callable[[str], None]] = None, max_tasks: int = 20,
                  fix_iters: int = 4) -> dict:
        """Phase 2: controller walks the task list; after each task the tests are re-run (fix loop) before moving on."""
        from atun.tools.planning import render_todos
        from atun.tools.shell import detect_test_command
        emit = on_event or (lambda m: None)
        todos = self.sess.todos
        done = sum(1 for x in todos if x["status"] == "done")
        try:
            for i, task in enumerate(todos[:max_tasks], 1):
                if task["status"] == "done":
                    continue
                task["status"] = "doing"
                emit(render_todos(todos))
                self.ask(TASK_PROMPT.format(spec=spec, i=i, n=len(todos), task=task["text"]), on_event=on_event)
                cmd = detect_test_command(self.sess.root)
                ok, reason = True, ""
                if cmd:
                    r = self.fix_loop(cmd, fix_iters, on_event)
                    ok, reason = r["success"], r.get("reason", "")
                task["status"] = "done" if ok else "failed"
                if not ok:
                    emit(render_todos(todos))
                    return {"success": False, "completed": done, "total": len(todos), "failed": task["text"],
                            "reason": reason}
                done += 1
            emit(render_todos(todos))
            return {"success": done == len(todos), "completed": done, "total": len(todos)}
        finally:
            self.sess.procs.stop_all()
