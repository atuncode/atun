"""Stall and loop detection for the agent loop (a per-file cap on tool calls is the narrow form of this; this is the general one).

observe() is called after every tool call. It answers None, "nudge" (tell the model it is stuck, once) or "stop"."""
import hashlib
import json
import re
from typing import Optional


def _sig(name: str, args: dict) -> str:
    return name + ":" + hashlib.sha1(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:12]


class LoopDetector:
    def __init__(self, repeat_limit: int = 3, error_limit: int = 5):
        self.repeat_limit, self.error_limit = repeat_limit, error_limit
        self.last: Optional[str] = None
        self.repeats = 0
        self.errors = 0
        self.nudged = False
        self.fail_counts: dict = {}
        self.seen: dict = {}                              # (call, result) -> how often, since the last file change
        self.message = self.NUDGE

    POLLING = frozenset({"bg_logs", "bg_status", "http_check", "todo_read"})      # asking again for the same thing is how you wait for a server

    EDITS = frozenset({"write_file", "edit_file", "replace_lines", "multi_edit", "apply_patch", "format_code"})   # after one, a re-run is a check, not a loop

    VOLATILE = re.compile(r"\btmp[\w-]{6,}|0x[0-9a-fA-F]+|\b\d+(?:\.\d+)?(?:ms|s)\b|\b\d\d:\d\d:\d\d(?:\.\d+)?")

    def observe(self, name: str, args: dict, result: str) -> Optional[str]:
        stuck = self._same_failure(name, args, result)
        sig = _sig(name, args)
        self.repeats = self.repeats + 1 if sig == self.last and name not in self.POLLING else 1
        self.last = sig
        self.errors = self.errors + 1 if result.lstrip().startswith(("error", "DENIED", "USER DECLINED", "REFUSED")) else 0
        again = 0                                         # the same call with the same answer, however many other steps lie between (A B A B ...)
        if name in self.EDITS:
            self.seen.clear()
        elif name not in self.POLLING:
            key = (sig, self.VOLATILE.sub("*", result))   # a new temp folder name or timing does not make it a new answer
            again = self.seen[key] = self.seen.get(key, 0) + 1
            times = self.seen[sig] = self.seen.get(sig, 0) + 1
            if times >= 10:
                return "halt"                             # the very same call ten times with no file change, whatever it printed
        if again >= 7:
            return "halt"                                 # nudging did not work: end it
        if self.repeats == 1 and again in (3, 5):         # back-to-back repeats are handled below
            self.nudged, self.message = True, self.AGAIN_NUDGE
            return "nudge" if again == 3 else "stop"
        if stuck == "stop":
            return "stop"
        if stuck == "nudge" and not self.nudged:
            self.nudged = True
            self.message = self.FAIL_NUDGE
            return "nudge"
        if result.startswith("error: wrong arguments for"):           # a retry that works resets the counters above, so count these on their own
            key = ("args", name, result.split(". ")[0])
            n = self.fail_counts[key] = self.fail_counts.get(key, 0) + 1
            if n in (3, 6):
                self.message = self.ARGS_NUDGE.format(name=name, error=result.split(". Call it again")[0][:300])
                return "nudge"
        denied = result.lstrip().startswith("DENIED")
        if denied and self.repeats >= 2 and not self.nudged:         # the same refused command twice: it will be refused every time
            self.nudged, self.message = True, self.DENIED_NUDGE
            return "nudge"
        if self.repeats >= self.repeat_limit or self.errors >= self.error_limit:
            if self.nudged:
                return "stop"
            self.nudged = True
            self.message = self.NUDGE
            self.repeats = self.errors = 0
            return "nudge"
        return None

    def _same_failure(self, name: str, args: dict, result: str) -> Optional[str]:
        """The same command family failing the same way again and again (reworded each time, so the plain repeat check misses it)."""
        if name not in ("run_shell", "run_tests", "run_code"):
            return None
        head = result.lstrip()[:12]
        if not head.startswith("[exit") or head.startswith(("[exit 0]", "[exit 0 ")):
            return None
        body = [l.strip() for l in result.splitlines()[1:] if l.strip()]
        if body:
            key = (name, head, body[0][:80])                      # same tool failing with the same message, however the command is worded
        else:                                                     # no message to compare (grep without a match...): only an identical command counts
            key = (name, head, str(args.get("command") or args.get("language") or ""))
        self.fail_counts[key] = self.fail_counts.get(key, 0) + 1
        n = self.fail_counts[key]
        return "stop" if n >= 6 else "nudge" if n >= 3 else None

    FAIL_NUDGE = ("[system notice] The same command has now failed the same way 3 times. Do NOT run it again unchanged. Read its "
                  "error output carefully: the cause is in it (a wrong path, a missing file, a wrong argument). Fix that cause, or stop "
                  "and report the failure to the user. If the user only asked you to test or check something, do not edit their "
                  "files to make it pass: report what fails and why.")
    ARGS_NUDGE = ("[system notice] You have made the same mistake calling {name} several times: {error}. Every such call is wasted. "
                  "Use exactly the parameter names it takes from now on.")
    DENIED_NUDGE = ("[system notice] That command is refused and will be refused EVERY time: stop trying it or variants of it. Do the part you can do without it, "
                    "and if it is really needed tell the user the exact command to run themselves, then carry on after they confirm.")
    AGAIN_NUDGE = ("[system notice] You already ran this exact step, more than once, and got the same result. You HAVE that information: do not run it or the "
                   "others you have been cycling through again. Use what you found: do the next new step, or write your answer now.")
    NUDGE = ("[system notice] You repeated the same step or kept hitting errors without progress. Stop and think: "
             "re-read the relevant code with read_file, then try a DIFFERENT approach (for example replace_lines with "
             "exact line numbers), or use ask_user if you are blocked.")
