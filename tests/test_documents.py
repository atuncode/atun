"""doc_write / doc_read round trips on the real tools installed here."""
import shutil

import pytest

from atun.runtime.session import Session
from atun.tools.registry import make_tools

MD = "# Title\n\nSome **bold** text.\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n- one\n- two\n"


def tools(tmp_path, mode="auto"):
    s = Session(root=tmp_path, mode=mode)
    return s, {t.name: t for t in make_tools(s)}


@pytest.mark.skipif(not shutil.which("pandoc"), reason="pandoc missing")
@pytest.mark.parametrize("name", ["a.docx", "a.odt", "a.html"])
def test_markdown_becomes_a_document_and_reads_back(tmp_path, name):
    s, t = tools(tmp_path)
    assert "created" in t["doc_write"].invoke({"path": name, "content": MD})
    back = t["doc_read"].invoke({"path": name})
    assert "Title" in back and "bold" in back and "two" in back


@pytest.mark.skipif(not (shutil.which("soffice") and shutil.which("pandoc")), reason="needs LibreOffice and pandoc")
def test_pdf_is_created_and_readable(tmp_path):
    s, t = tools(tmp_path)
    assert "created" in t["doc_write"].invoke({"path": "r.pdf", "content": MD})
    assert "Title" in t["doc_read"].invoke({"path": "r.pdf"})


def test_spreadsheets_from_csv_and_json(tmp_path):
    s, t = tools(tmp_path)
    assert "3 rows" in t["doc_write"].invoke({"path": "x.xlsx", "content": "name,qty\napple,3\npear,5\n"})
    assert "apple | 3" in t["doc_read"].invoke({"path": "x.xlsx"})
    assert "created" in t["doc_write"].invoke({"path": "j.xlsx", "content": '[{"k": "a", "v": 1}, {"k": "b", "v": 2}]'})
    assert "k | v" in t["doc_read"].invoke({"path": "j.xlsx"})
    t["doc_write"].invoke({"path": "c.csv", "content": '[["a","b"],[1,2]]'})
    assert (tmp_path / "c.csv").read_text().splitlines() == ["a,b", "1,2"]


def test_safety_rules(tmp_path):
    s, t = tools(tmp_path)
    t["doc_write"].invoke({"path": "keep.md", "content": "one"})
    assert "REFUSED" in t["doc_write"].invoke({"path": "keep.md", "content": "two"})
    assert (tmp_path / "keep.md").read_text() == "one"
    assert "unsupported type" in t["doc_write"].invoke({"path": "a.xyz", "content": "x"})
    assert "created" in t["doc_write"].invoke({"path": "keep.md", "content": "three", "overwrite": True})
    s.confirm_edit = lambda p, d: False
    s.mode = "manual"
    assert "DECLINED" in t["doc_write"].invoke({"path": "new.md", "content": "x"}) and not (tmp_path / "new.md").exists()
    s.plan_only = True
    assert "plan mode" in t["doc_write"].invoke({"path": "p.md", "content": "x"})


def test_a_created_document_can_be_undone(tmp_path):
    s, t = tools(tmp_path)
    t["doc_write"].invoke({"path": "gone.csv", "content": "a,b\n1,2"})
    assert (tmp_path / "gone.csv").exists() and "removed new file" in t["undo_last_edit"].invoke({})
    assert not (tmp_path / "gone.csv").exists()
