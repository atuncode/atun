"""Charts, flow diagrams and their use inside rich documents (cards, grids, frames, DOCX)."""
import xml.dom.minidom as md

import pytest

from atun.runtime.session import Session
from atun.tools import charts
from atun.tools.registry import make_tools
from atun.tools.richdoc import THEMES, DocError, to_docx, to_html

T = THEMES["ocean"]
DATA = "Month, 2025, 2026\nJul, 42, 36\nAug, 44, 35\nSep, 47, 33"


def test_parse_data_detects_headers_including_year_headers():
    names, cats, vals = charts.parse_data(DATA)
    assert names == ["2025", "2026"] and cats == ["Jul", "Aug", "Sep"] and vals == [[42, 44, 47], [36, 35, 33]]
    names, cats, vals = charts.parse_data("Compute, 52\nStorage, 21")
    assert cats == ["Compute", "Storage"] and vals == [[52, 21]] and names == [""]
    assert charts.parse_data("Q, a, b\nx, 1, 2")[0] == ["a", "b"]
    assert charts.parse_data("| k | v |\n|---|---|\n| a | $1,5 |".replace("$1,5", "7"))[1] == ["a"]       # markdown table rows work too
    assert charts.parse_data("2025, 3\n2026, 4", header=False)[1] == ["2025", "2026"]


def test_bad_data_is_an_error_not_an_empty_chart():
    for bad in ("", "just words\nmore words"):
        with pytest.raises(ValueError):
            charts.parse_data(bad)
    with pytest.raises(ValueError, match="unknown chart type"):
        charts.render_chart("radar", DATA, T)


@pytest.mark.parametrize("kind", charts.CHARTS)
@pytest.mark.parametrize("narrow", [False, True])
def test_every_chart_type_is_valid_svg_with_its_data(kind, narrow):
    body = "Compute, 52\nStorage, 21\nNetwork, 14" if kind in ("pie", "donut") else DATA
    svg = charts.render_chart(kind, body, T, unit="$", narrow=narrow)
    md.parseString(svg)
    assert svg.startswith("<svg") and ("Compute" in svg if kind in ("pie", "donut") else "Aug" in svg or "Jul" in svg)
    assert ('width="400"' in svg) == narrow


def test_negative_values_and_single_point_do_not_crash():
    md.parseString(charts.render_chart("bar", "a, -5\nb, 10", T))
    md.parseString(charts.render_chart("line", "a, 3", T))
    md.parseString(charts.render_chart("donut", "a, 0\nb, 5", T))


def test_flow_layers_labels_and_cycles():
    labels, edges = charts.parse_flow("Client -> API: https -> DB[Postgres]\nAPI -> Cache")
    assert labels == {"Client": "Client", "API": "API", "DB": "Postgres", "Cache": "Cache"} and ("Client", "API", "") in edges
    assert ("API", "DB", "https") in charts.parse_flow("Client -> API: https -> DB")[1]          # `A: label -> B` labels the edge leaving A
    svg = charts.render_flow("Client -> API -> DB\nAPI -> Cache", T)
    md.parseString(svg)
    assert "Postgres" not in svg and "Cache" in svg
    md.parseString(charts.render_flow("A -> B -> A", T))                      # a cycle must terminate
    md.parseString(charts.render_flow("A -> B -> C", T, "TB"))
    with pytest.raises(ValueError):
        charts.render_flow("", T)


DOC = """---
title: Charts
---
::: grid cols=2
::: card icon=chart title="Cost"
::: chart type=bar unit="$"
Month, 2025, 2026
Jul, 42, 36
Aug, 44, 35
:::
| Service | SLO |
|---|---|
| API | 99.9% |
:::
::: card title="Mix"
::: chart type=pie
A, 1
B, 2
:::
:::
:::
::: frame title="Flow"
::: flow
Client -> API -> DB
:::
:::
"""


def test_html_embeds_charts_and_flows_in_cards_with_a_table_beside_them(tmp_path):
    h = to_html(DOC, tmp_path, tmp_path)
    assert h.count('<figure class="chart"') == 3 and h.count("<svg") >= 3 and "<table>" in h and "99.9%" in h
    assert 'width="400"' in h                                                 # charts inside a 2-column grid use the compact layout
    assert 'width="640"' not in h.split("Flow")[0]


def test_docx_gets_pictures_for_charts_and_the_table_inside_the_card(tmp_path):
    pytest.importorskip("cairosvg")
    from docx import Document
    f = tmp_path / "c.docx"
    to_docx(DOC, f, tmp_path, tmp_path)
    d = Document(str(f))
    assert len(d.inline_shapes) == 4                                         # three charts + the card's icon picture
    cells = [c.text for t in d.tables for r in t.rows for c in r.cells]
    assert any("Cost" in c for c in cells)
    inner = [t for tbl in d.tables for r in tbl.rows for c in r.cells for t in c.tables]
    assert any("API" in c.text for t in inner for r in t.rows for c in r.cells)            # the markdown table lives inside the card cell


def test_docx_without_a_rasteriser_falls_back_to_a_data_table(tmp_path, monkeypatch):
    from docx import Document
    monkeypatch.setattr("atun.tools.charts.svg_to_png", lambda svg, width_px=1280: None)
    f = tmp_path / "c.docx"
    to_docx("::: chart type=bar title=\"Cost\"\n" + DATA + "\n:::\n::: flow\nA -> B\n:::\n", f, tmp_path, tmp_path)
    d = Document(str(f))
    assert not d.inline_shapes and any("Aug" in c.text for t in d.tables for r in t.rows for c in r.cells) and any("A → B" in p.text for p in d.paragraphs)


def test_doc_write_reports_a_bad_chart_instead_of_a_plain_fallback(tmp_path):
    t = {x.name: x for x in make_tools(Session(root=tmp_path, mode="auto"))}
    out = t["doc_write"].invoke({"path": "x.docx", "content": "::: chart type=bar title=\"Oops\"\nno numbers here\n:::\n"})
    assert out.startswith("error") and "Oops" in out and "chart needs rows" in out and not (tmp_path / "x.docx").exists()
    assert isinstance(DocError("x"), ValueError)


def test_flow_layout_survives_cycles_that_leave_gaps_in_the_layers_and_ignores_stray_lines():
    svg = charts.render_flow("A -> B\nB -> A\nX\nY -> Z", T)                              # a cycle plus a lone node: layers are not contiguous
    md.parseString(svg)
    svg = charts.render_flow("A -> B\nB -> A\n\n| only |\n|---|\n", T)                    # a forgotten closing ::: swallows the next markdown
    md.parseString(svg)
    assert "only" not in svg
    labels, _ = charts.parse_flow("Client -> API\nsome prose line here\n# heading\n- item")
    assert set(labels) == {"Client", "API"}
