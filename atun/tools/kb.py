"""kb (ranked project search over the index) and remember (per-project learned notes)."""
import time

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.tools.common import cut as _cut


def make_kb_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def kb(query: str, limit: int = 8) -> str:
        """Search the whole project index by words (names, concepts, error text): ranked symbols and code snippets with file:line. Cheaper than reading files; use it to find where something is, then read_file the spot."""
        try:
            if time.time() - sess.kb.last_refresh > 30 or sess._kb_mark != len(sess.edits):
                sess.kb_refresh()                          # also right after any edit, so the index never lags behind the agent's own changes
                sess._kb_mark = len(sess.edits)
            hits = sess.kb.search(query, max(1, min(limit, 20)))
            if not hits:
                return f"no matches for {query!r} (indexed {sess.kb.stats()['files']} files). Try other words or search with a regex."
            rows = []
            for h in hits:
                if h["kind"] == "symbol":
                    rows.append(f"{h['path']}:{h['line']}  {h['text']}  -- {sess.kb.summary(h['path'])}".rstrip(" -"))
                else:
                    rows.append(f"{h['path']}:{h['line']}-{h['end']}\n{h['text']}")
            return _cut("\n".join(rows))
        except Exception as e:
            return f"error: {e}"

    @tool
    @hooked
    def remember(note: str, forget_id: int = 0) -> str:
        """Save one durable fact about THIS project (how to run tests, a convention, a pitfall you hit) so future sessions know it; forget_id removes a wrong note. Keep notes short and factual."""
        try:
            if forget_id:
                return f"forgot note {forget_id}" if sess.notes.forget(forget_id) else f"no note {forget_id}"
            if not note.strip():
                return "error: empty note"
            return f"remembered as note {sess.notes.add(note)}"
        except Exception as e:
            return f"error: {e}"

    return [kb, remember]
