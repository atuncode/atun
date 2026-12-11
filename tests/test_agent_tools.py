
import pytest

from atun.code.errors import enrich
from atun.code.repomap import find_definitions, repo_map
from atun.core.agent import ProjectAgent
from atun.core.fixloop import failure_signature
from atun.runtime.session import Session
from atun.tools.registry import make_tools


@pytest.fixture
def proj(tmp_path):
    (tmp_path / "m.py").write_text("def add(a, b):\n    return a - b\n\nclass K:\n    def go(self):\n        return add(1, 2)\n")
    (tmp_path / "t.c").write_text("#include <stdio.h>\nint helper(int x) {\n    return x;\n}\nint main(void) { return helper(0); }\n")
    (tmp_path / "x.pl").write_text("sub greet { print \"hi\\n\"; }\npackage Foo;\n")
    return tmp_path


def T(sess):
    return {t.name: t for t in make_tools(sess)}


def S(proj, **kw):
    return Session(root=proj, mode="auto", **kw)


def test_repo_map_and_find_symbol(proj):
    m = repo_map(proj)
    assert "m.py" in m and "def add:1" in m and "class K:4" in m and "K.go" in m
    assert "helper" in m and "greet" in m
    assert find_definitions(proj, "add") == ["m.py:1: def add"]
    out = T(S(proj))["find_symbol"].invoke({"name": "add"})
    assert "definitions:" in out and "m.py:1" in out and "m.py:6" in out      # definition + a reference


def test_edit_exact_ignores_line_number_prefix(proj):
    out = T(S(proj))["edit_file"].invoke({"path": "m.py", "old": "2\t    return a - b", "new": "    return a + b"})
    assert "syntax OK" in out and "a + b" in (proj / "m.py").read_text()


def test_edit_fuzzy_whitespace_and_reindent(proj):
    # model lost the indentation on every line of a multi-line snippet -> exact match fails, fuzzy match succeeds
    out = T(S(proj))["edit_file"].invoke({"path": "m.py", "old": "def add(a, b):\nreturn a - b",
                                          "new": "def add(a, b):\n    return a + b"})
    assert "ignoring whitespace" in out
    assert (proj / "m.py").read_text().startswith("def add(a, b):\n    return a + b\n")


def test_edit_exact_substring_without_indent(proj):
    out = T(S(proj))["edit_file"].invoke({"path": "m.py", "old": "return a - b", "new": "return a + b"})
    assert "syntax OK" in out and "    return a + b" in (proj / "m.py").read_text()


def test_edit_ambiguous_and_missing(proj):
    (proj / "d.py").write_text("x = 1\nx = 1\n")
    t = T(S(proj))
    assert "matches 2 places" in t["edit_file"].invoke({"path": "d.py", "old": "x = 1", "new": "x = 2"})
    assert "not found" in t["edit_file"].invoke({"path": "d.py", "old": "nope", "new": "y"})
    t["edit_file"].invoke({"path": "d.py", "old": "x = 1", "new": "x = 2", "replace_all": True})
    assert (proj / "d.py").read_text() == "x = 2\nx = 2\n"


def test_replace_lines_insert_and_range(proj):
    t = T(S(proj))
    t["replace_lines"].invoke({"path": "m.py", "start_line": 2, "end_line": 2, "new": "    return a + b"})
    assert (proj / "m.py").read_text().splitlines()[1] == "    return a + b"
    t["replace_lines"].invoke({"path": "m.py", "start_line": 1, "end_line": 0, "new": "# header"})   # insert
    assert (proj / "m.py").read_text().splitlines()[0] == "# header"
    assert "invalid range" in t["replace_lines"].invoke({"path": "m.py", "start_line": 99, "end_line": 99, "new": "x"})


def test_syntax_error_reported_and_undo(proj):
    s = S(proj)
    t = T(s)
    out = t["edit_file"].invoke({"path": "m.py", "old": "return a - b", "new": "return a +"})
    assert "SYNTAX ERROR" in out
    assert "restored" in t["undo_last_edit"].invoke({})
    assert "a - b" in (proj / "m.py").read_text()
    assert s.undo() == "nothing to undo"


def test_undo_new_file(proj):
    s = S(proj)
    T(s)["write_file"].invoke({"path": "new.py", "content": "x = 1\n"})
    assert (proj / "new.py").exists()
    assert "removed new file" in s.undo() and not (proj / "new.py").exists()


def test_c_error_gets_source_context(proj):
    (proj / "bad.c").write_text("int main(void) {\n    int y = ;\n    return y;\n}\n")
    out = T(S(proj))["run_shell"].invoke({"command": "gcc bad.c -o /dev/null"})
    assert "[exit 1]" in out and "source context" in out and "int y = ;" in out and ">" in out


def test_python_traceback_context(proj):
    (proj / "boom.py").write_text("def f():\n    return 1 / 0\n\nf()\n")
    out = T(S(proj))["run_shell"].invoke({"command": "python boom.py"})
    assert "ZeroDivisionError" in out and "return 1 / 0" in out.split("source context")[1]


def test_enrich_ignores_outside_root(tmp_path):
    out = enrich('File "/etc/passwd", line 1', tmp_path)
    assert "source context" not in out


def test_failure_signature_ignores_timings():
    assert failure_signature("FAILED x in 0.12s") == failure_signature("FAILED x in 0.98s")


class FakeAgent(ProjectAgent):
    """ProjectAgent whose 'model' applies scripted fixes, so the fix loop is tested without an LLM."""
    def __init__(self, sess, fixes):
        super().__init__(sess)
        self.fixes, self.calls = list(fixes), 0

    def ask(self, text, on_event=None):
        self.calls += 1
        if self.fixes:
            self.fixes.pop(0)()
        return "ok"


def test_fix_loop_converges(proj):
    (proj / "test_m.py").write_text("from m import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    s = S(proj)
    fix = lambda: T(s)["edit_file"].invoke({"path": "m.py", "old": "return a - b", "new": "return a + b"})
    a = FakeAgent(s, [fix])
    r = a.fix_loop("python -m pytest -q -x", max_iters=4)
    assert r["success"] and r["iterations"] == 2 and a.calls == 1


def test_fix_loop_stops_when_stuck(proj):
    (proj / "test_m.py").write_text("from m import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    a = FakeAgent(S(proj), [])           # model never changes anything
    r = a.fix_loop("python -m pytest -q -x", max_iters=8)
    assert not r["success"] and "no progress" in r["reason"] and a.calls == 6   # 2 iterations x (ask + 2 escalating no-edit nudges)


def test_fix_loop_declined_command_stops(proj):
    s = Session(root=proj, mode="manual", confirm=lambda c, r: False)
    r = FakeAgent(s, []).fix_loop("python -c 'raise SystemExit(1)'")
    assert not r["success"] and "DECLINED" in r["reason"]
