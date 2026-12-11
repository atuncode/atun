"""Read-before-edit: edits to existing files need a read of their current content."""
import pytest

from atun.runtime.session import Session
from atun.tools.registry import make_tools


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv("ATUN_REQUIRE_READ", "1")


def tools(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    return s, {t.name: t for t in make_tools(s)}


def test_edit_refused_until_the_file_is_read(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    s, t = tools(tmp_path)
    assert "not read" in t["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 2"})
    assert (tmp_path / "a.py").read_text() == "x = 1\n"
    t["read_file"].invoke({"path": "a.py"})
    assert "edited" in t["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 2"})
    assert "edited" in t["edit_file"].invoke({"path": "a.py", "old": "x = 2", "new": "x = 3"})   # own write counts as seen


def test_stale_file_must_be_read_again(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    s, t = tools(tmp_path)
    t["read_file"].invoke({"path": "a.py"})
    f.write_text("x = 99\n")                                   # changed behind our back
    assert "changed on disk" in t["replace_lines"].invoke({"path": "a.py", "start_line": 1, "end_line": 1, "new": "x = 2"})
    t["read_file"].invoke({"path": "a.py"})
    assert "edited" in t["replace_lines"].invoke({"path": "a.py", "start_line": 1, "end_line": 1, "new": "x = 2"})


def test_new_files_and_overwrites(tmp_path):
    (tmp_path / "old.txt").write_text("keep")
    s, t = tools(tmp_path)
    assert "edited new.txt" in t["write_file"].invoke({"path": "new.txt", "content": "hi"})
    assert "not read" in t["write_file"].invoke({"path": "old.txt", "content": "gone"})
    assert (tmp_path / "old.txt").read_text() == "keep"


def test_undo_keeps_the_file_known(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    s, t = tools(tmp_path)
    t["read_file"].invoke({"path": "a.py"})
    t["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 2"})
    t["undo_last_edit"].invoke({})
    assert "edited" in t["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 5"})
