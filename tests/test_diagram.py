"""diagram tool: dependency picture built from the code, raw DOT, overwrite, and regeneration of every saved diagram."""
import json
import shutil

import pytest

from atun.runtime.session import Session
from atun.tools.diagrams.render import imports_spec, reduce_edges
from atun.tools.diagrams.tools import regenerate
from atun.tools.registry import make_tools


@pytest.fixture
def proj(tmp_path):
    for d in ("pkg/core", "pkg/ui", "pkg/util", "pkg/base"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "pkg/ui/b.py").write_text("from pkg.core import a\nfrom pkg.util import helpers\n")
    (tmp_path / "pkg/core/a.py").write_text("from pkg.util import helpers\nimport os\n")
    (tmp_path / "pkg/util/helpers.py").write_text("import json\n")
    (tmp_path / "pkg/base/x.py").write_text("VALUE = 1\n")
    return tmp_path


def tools(root):
    s = Session(root=root, mode="auto")
    return s, {t.name: t for t in make_tools(s)}


def test_transitive_reduction_keeps_structure_not_every_import():
    assert reduce_edges({("a", "b"), ("b", "c"), ("a", "c")}) == {("a", "b"), ("b", "c")}


def test_imports_spec_is_built_from_the_code_and_ignores_outside_imports(proj):
    s, _ = tools(proj)
    spec = imports_spec(s)
    ids = {n["id"] for n in spec["nodes"]}
    assert ids == {"pkg/ui", "pkg/core", "pkg/util"} and "base" not in str(spec)                  # nobody imports base yet
    edges = {(e["from"], e["to"]) for e in spec["edges"]}
    assert edges == {("pkg/ui", "pkg/core"), ("pkg/core", "pkg/util")}                 # ui->util is implied through core: reduced away
    assert all(n["sublabel"].endswith(("file", "files")) for n in spec["nodes"])


def test_the_dependency_picture_is_drawn_overwritten_and_regenerated(proj):
    s, t = tools(proj)
    assert "drew docs/diagrams/code_layers.svg" in t["diagram"].invoke({"path": "docs/diagrams/code_layers.svg", "kind": "imports"})
    svg = (proj / "docs/diagrams/code_layers.svg").read_text()
    assert "<svg" in svg and "core" in svg and "ui" in svg
    assert "REFUSED" in t["diagram"].invoke({"path": "docs/diagrams/code_layers.svg", "kind": "imports"})
    (proj / "pkg/ui/c.py").write_text("from pkg.base import x\n")                        # the code changes...
    assert "drew" in t["diagram"].invoke({"path": "docs/diagrams/code_layers.svg", "kind": "imports", "overwrite": True})
    assert "base" in (proj / "docs/diagrams/code_layers.svg").read_text()               # ...and the picture follows
    spec = {"title": "Flow", "nodes": [{"id": "a", "label": "Client"}, {"id": "b", "label": "Server"}], "edges": [{"from": "a", "to": "b", "label": "HTTPS"}]}
    t["diagram"].invoke({"path": "docs/diagrams/flow.svg", "spec": json.dumps(spec)})
    (proj / "docs/diagrams/flow.json").write_text(json.dumps({**spec, "title": "Flow v2"}))
    done = regenerate(s, t)
    assert any("flow.svg" in line for line in done) and any("code_layers.svg" in line for line in done)
    assert "Flow v2" in (proj / "docs/diagrams/flow.svg").read_text()
    assert regenerate(s, t, only="nothing-matches")[0].startswith("no diagrams to regenerate")


def test_errors_and_plan_mode(proj):
    s, t = tools(proj)
    assert "needs nodes" in t["diagram"].invoke({"path": "d.svg", "spec": "{}"})
    assert "use a .svg" in t["diagram"].invoke({"path": "d.txt", "spec": "{}"})
    assert "kind must be" in t["diagram"].invoke({"path": "d.svg", "kind": "nope"})
    assert "valid DOT" in t["diagram"].invoke({"path": "d.svg", "kind": "dot", "spec": "nonsense"})
    s.plan_only = True
    assert "plan mode" in t["diagram"].invoke({"path": "d.svg", "kind": "imports"})


@pytest.mark.skipif(not shutil.which("dot"), reason="graphviz missing")
def test_raw_dot_is_rendered_with_graphviz(proj):
    s, t = tools(proj)
    assert "from DOT" in t["diagram"].invoke({"path": "g.svg", "kind": "dot", "spec": "digraph G { a -> b -> c }"})
    assert (proj / "g.svg").read_text().count("<g id=\"node") == 3
    assert "removed new file" in t["undo_last_edit"].invoke({})


def test_tests_are_ignored_and_a_two_way_import_keeps_the_stronger_direction(tmp_path):
    for d in ("app/api", "app/store", "tests"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "app/api/a.py").write_text("from app.store import s1\nfrom app.store import s2\n")
    (tmp_path / "app/api/b.py").write_text("from app.store import s3\n")
    (tmp_path / "app/store/s1.py").write_text("from app.api import a\n")                   # a type-only style back import
    (tmp_path / "app/store/s2.py").write_text("")
    (tmp_path / "app/other.py").write_text("from app.store import s1\n")
    (tmp_path / "app/api/test_a.py").write_text("from app.store import s1\n")
    (tmp_path / "tests/test_x.py").write_text("from app.api import a\n")
    s, _ = tools(tmp_path)
    spec = imports_spec(s)
    assert {(e["from"], e["to"]) for e in spec["edges"]} == {("app/api", "app/store"), ("app/other", "app/store")}
    assert "tests" not in {n["id"] for n in spec["nodes"]} and {n["id"] for n in spec["nodes"]} == {"app/api", "app/store", "app/other"}
