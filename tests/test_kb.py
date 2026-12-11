"""Knowledge base: incremental index, ranked search, imports, notes, tools, and overview integration."""
import pytest

from atun.code.kb import KnowledgeBase, fts_query, split_identifiers
from atun.core.agent import project_context
from atun.runtime.session import Session
from atun.tools.registry import make_tools


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "proj"
    (p / "app").mkdir(parents=True)
    (p / "app" / "billing.py").write_text('"""Invoice totals and tax."""\nimport json\nfrom app.util import money\n\n\ndef compute_invoice_total(items):\n    return sum(money(i) for i in items)\n')
    (p / "app" / "util.py").write_text('"""Small helpers."""\n\n\ndef money(x):\n    return round(x, 2)\n')
    (p / "web.js").write_text("const fs = require('fs');\nfunction renderPage(req) { return 'ok'; }\n")
    return p


def kb_for(proj, tmp_path):
    return KnowledgeBase(proj, tmp_path / "kb.sqlite")


def test_split_identifiers_and_query_building():
    assert split_identifiers("parseHttpHeader compute_invoice_total") == "compute header http invoice parse total"
    assert fts_query("why is invoice_total wrong?") == '"why" OR "is" OR "invoice" OR "total" OR "wrong"'


def test_search_finds_symbols_and_concepts_with_file_and_line(proj, tmp_path):
    kb = kb_for(proj, tmp_path)
    assert kb.refresh()["files"] == 3
    hits = kb.search("compute_invoice_total")
    assert hits[0]["kind"] == "symbol" and hits[0]["path"] == "app/billing.py" and hits[0]["line"] == 6
    hits = kb.search("invoice tax totals")                     # natural words, no exact symbol
    assert any(h["path"] == "app/billing.py" for h in hits)
    assert kb.summary("app/billing.py") == "Invoice totals and tax."
    assert kb.importers("app.util") == ["app/billing.py"] and kb.importers("fs") == ["web.js"]


def test_refresh_is_incremental_and_handles_edits_and_deletes(proj, tmp_path):
    kb = kb_for(proj, tmp_path)
    kb.refresh()
    assert kb.refresh() == {"added": 0, "changed": 0, "removed": 0, "files": 3}
    (proj / "app" / "util.py").write_text("def vat(x):\n    return x * 0.2\n")
    (proj / "web.js").unlink()
    (proj / "new.py").write_text("def brand_new():\n    pass\n")
    assert kb.refresh() == {"added": 1, "changed": 1, "removed": 1, "files": 3}
    assert kb.search("vat")[0]["path"] == "app/util.py"
    assert all(h["kind"] != "symbol" or h["path"] != "app/util.py" for h in kb.search("money"))   # the old symbol is gone
    assert not kb.search("renderPage") and kb.search("brand_new")[0]["path"] == "new.py"


def test_deny_filter_and_persistence(proj, tmp_path):
    kb = kb_for(proj, tmp_path)
    kb.refresh(deny=lambda rel: rel.startswith("app/"))
    assert kb.stats()["files"] == 1
    kb.refresh()
    kb.close()
    again = kb_for(proj, tmp_path)
    assert again.refresh()["added"] == 0 and again.stats()["files"] == 3          # survives restarts


def test_notes_are_a_markdown_file_the_user_can_read_and_edit(proj):
    from atun.code.notes import Notes
    n = Notes(proj)
    a = n.add("run tests with `make test`")
    assert n.add("run   tests with `make test`") == a                                  # same note, whitespace aside: no duplicate
    b = n.add("db is postgres 15")
    text = (proj / ".atun/notes.md").read_text()
    assert text.startswith("# atun notes") and "- run tests with `make test`\n- db is postgres 15\n" in text
    (proj / ".atun/notes.md").write_text(text + "- edited by hand\n")                    # the file is the source of truth
    assert [t for _i, t in n.list()][-1] == "edited by hand" and "make test" in n.text()
    assert n.forget(b) and not n.forget(99) and "postgres" not in (proj / ".atun/notes.md").read_text()
    assert len(n.text(max_chars=5)) == 0


def test_old_notes_from_the_sqlite_index_are_imported_once(proj, tmp_path):
    s = Session(root=proj, mode="auto")
    s.kb.db.execute("INSERT INTO notes(text, created) VALUES('legacy fact', 0)")
    s.kb.db.commit()
    assert [t for _i, t in s.notes.list()] == ["legacy fact"] and (proj / ".atun/notes.md").exists()
    s.kb.db.execute("INSERT INTO notes(text, created) VALUES('added later to the old table', 0)")
    s2 = Session(root=proj, mode="auto")
    assert [t for _i, t in s2.notes.list()] == ["legacy fact"]                          # imported once; the table is ignored afterwards


def test_tools_and_overview(proj, tmp_path):
    s = Session(root=proj, mode="auto")
    t = {x.name: x for x in make_tools(s)}
    assert "billing.py:6" in t["kb"].invoke({"query": "compute_invoice_total"})
    assert "no matches" in t["kb"].invoke({"query": "zzzqqq"})
    assert "remembered as note 1" in t["remember"].invoke({"note": "tests: pytest -q"})
    assert "learned notes" in project_context(s) and "pytest -q" in project_context(s)
    assert "forgot note 1" in t["remember"].invoke({"note": "", "forget_id": 1})
    assert "learned notes" not in project_context(s)


def test_kb_sees_the_agents_own_edit_immediately(proj):
    s = Session(root=proj, mode="auto")
    t = {x.name: x for x in make_tools(s)}
    t["kb"].invoke({"query": "compute_invoice_total"})                       # first refresh
    t["read_file"].invoke({"path": "app/util.py"})
    t["write_file"].invoke({"path": "app/util.py", "content": "def freshly_added_function():\n    return 1\n"})
    assert "util.py" in t["kb"].invoke({"query": "freshly_added_function"})  # no 30-second lag
