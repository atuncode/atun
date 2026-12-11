"""apply_patch and multi_edit: atomic, content-located hunks, read-before-edit respected."""
import pytest

from atun.runtime.session import Session
from atun.tools.patch import apply_hunks, parse
from atun.tools.registry import make_tools

SRC = "def a():\n    return 1\n\n\ndef b():\n    return 2\n\n\ndef c():\n    return 3\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_REQUIRE_READ", "1")
    (tmp_path / "m.py").write_text(SRC)
    (tmp_path / "n.py").write_text("x = 1\n")
    s = Session(root=tmp_path, mode="auto")
    t = {x.name: x for x in make_tools(s)}
    return tmp_path, s, t


def read(t, *paths):
    for p in paths:
        t["read_file"].invoke({"path": p})


def test_multi_hunk_patch_with_wrong_line_numbers_still_applies(env):
    root, s, t = env
    read(t, "m.py")
    patch = ("--- a/m.py\n+++ b/m.py\n@@ -99,3 +99,3 @@\n def a():\n-    return 1\n+    return 10\n \n"
             "@@ -1,3 +1,3 @@\n def c():\n-    return 3\n+    return 30\n")
    assert "edited m.py" in t["apply_patch"].invoke({"patch": patch})
    assert (root / "m.py").read_text() == SRC.replace("return 1", "return 10").replace("return 3", "return 30")


def test_all_or_nothing_across_files(env):
    root, s, t = env
    read(t, "m.py", "n.py")
    patch = ("--- a/n.py\n+++ b/n.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
             "--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-def nonexistent():\n+def z():\n")
    out = t["apply_patch"].invoke({"patch": patch})
    assert "does not match" in out and (root / "n.py").read_text() == "x = 1\n" and (root / "m.py").read_text() == SRC


def test_create_new_file_and_refuse_delete_and_unread(env):
    root, s, t = env
    assert "edited new.txt" in t["apply_patch"].invoke({"patch": "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,2 @@\n+hello\n+world\n"})
    assert (root / "new.txt").read_text() == "hello\nworld\n"
    assert "not read" in t["apply_patch"].invoke({"patch": "--- a/n.py\n+++ b/n.py\n@@ -1 +1 @@\n-x = 1\n+x = 9\n"})
    assert "deleting files" in t["apply_patch"].invoke({"patch": "--- a/n.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"})
    assert "no file sections" in t["apply_patch"].invoke({"patch": "just words"})


def test_whitespace_tolerant_match():
    h = parse("--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n   keep\n-old\n+new\n")[0].hunks
    out, why = apply_hunks("keep\nold\n", h)                     # model indented the context differently
    assert out == "keep\nnew\n" and not why


def test_multi_edit(env):
    root, s, t = env
    assert "not read" in t["multi_edit"].invoke({"path": "m.py", "edits": [{"old": "return 1", "new": "return 5"}]})
    read(t, "m.py")
    ok = t["multi_edit"].invoke({"path": "m.py", "edits": [{"old": "return 1", "new": "return 5"}, {"old": "return 2", "new": "return 6"}]})
    assert "2 edits" in ok and "return 5" in (root / "m.py").read_text() and "return 6" in (root / "m.py").read_text()
    bad = t["multi_edit"].invoke({"path": "m.py", "edits": [{"old": "return 5", "new": "x"}, {"old": "nope", "new": "y"}]})
    assert "edit 2" in bad and "return 5" in (root / "m.py").read_text()                 # nothing from the first edit was kept
    amb = t["multi_edit"].invoke({"path": "m.py", "edits": [{"old": "return", "new": "x"}]})
    assert "matches 3 places" in amb
