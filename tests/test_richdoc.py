"""Rich documents: parsing of front matter and ::: blocks, HTML design, DOCX structure, PDF cover + pages (real Chromium when available)."""
import shutil

import pytest

from atun.runtime.session import Session
from atun.tools.registry import make_tools
from atun.tools.richdoc import ICONS, Doc, parse, pdf_available, svg_icon, to_docx, to_html

SRC = """---
title: Health Report
subtitle: Q4
author: Platform Team
date: 2026-11-25
theme: forest
toc: true
---
## Summary

Text with **bold**.

::: grid cols=2
::: stat value="99.9%" label="Uptime" color=green icon=check
:::
::: card icon=rocket color=blue title="Fast"
Deploys in `6 min`.
:::
:::

::: callout type=warning title="Careful"
Risk here.
:::

::: frame title="Diagram"
```
a ::: b
```
:::

## Data

| a | b |
|---|---|
| 1 | 2 |
"""


def test_parse_front_matter_nesting_and_code_fences():
    d = parse(SRC)
    assert d.meta["title"] == "Health Report" and d.meta["toc"] is True and d.theme["primary"] == "#1F6F4A"
    kinds = [n.kind for n in d.body]
    assert kinds == ["md", "grid", "callout", "frame", "md"]
    grid = d.body[1]
    assert grid.attrs["cols"] == "2" and [c.kind for c in grid.children] == ["stat", "card"] and grid.children[0].attrs["value"] == "99.9%"
    assert "a ::: b" in d.body[3].children[0].text                       # ::: inside a code fence is content, not a directive


def test_plain_markdown_without_front_matter_still_parses():
    d = parse("# Hi\n\n---\nnot: front matter\n")
    assert isinstance(d, Doc) and d.meta["title"] == "Hi" and "date" in d.meta and d.body[0].kind == "md"      # the first heading became the cover title


def test_html_has_cover_toc_cards_icons_and_escapes(tmp_path):
    h = to_html(SRC.replace("Health Report", "A <b>&</b> B"), tmp_path, tmp_path)
    assert 'class="cover"' in h and "A &lt;b&gt;&amp;&lt;/b&gt; B" in h and "Contents" in h and 'href="#summary"' in h
    assert 'class="grid"' in h and 'class="stat"' in h and 'class="card"' in h and "<svg" in h and "6 min</code>" in h
    assert 'class="callout"' in h and 'class="frame"' in h and "#1F6F4A" in h and "<table>" in h
    assert h.count('href="#summary"') == 1                                # building twice does not duplicate the contents


def test_every_icon_is_valid_svg_markup():
    import xml.dom.minidom as md
    for name in ICONS:
        md.parseString(svg_icon(name))


def test_local_images_are_embedded_but_outside_files_and_urls_are_not(tmp_path):
    (tmp_path / "p").mkdir()
    (tmp_path / "p" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\nxx")
    out = tmp_path.parent / "secret.png"
    out.write_bytes(b"\x89PNGsecret")
    h = to_html("![a](logo.png)\n\n![b](../../secret.png)\n\n![c](https://x.org/i.png)", tmp_path / "p", tmp_path)
    assert "data:image/png;base64" in h and "../../secret.png" in h and "https://x.org/i.png" in h and h.count("data:image") == 1


def test_docx_structure(tmp_path):
    from docx import Document
    f = tmp_path / "r.docx"
    assert "docx with cover" in to_docx(SRC, f, tmp_path, tmp_path)
    d = Document(str(f))
    text = "\n".join(p.text for p in d.paragraphs)
    cells = " ".join(c.text for t in d.tables for r in t.rows for c in r.cells)
    assert "Contents" in text and "Summary" in text and "Health Report" in cells and "99.9%" in cells and "Careful" in cells and "Fast" in cells
    assert len(d.tables) >= 5 and d.sections[0].different_first_page_header_footer
    assert "Health Report" in d.sections[0].header.paragraphs[0].text


def doc_tools(tmp_path):
    s = Session(root=tmp_path, mode="auto")
    return {t.name: t for t in make_tools(s)}


def test_doc_write_designs_docx_and_html_and_doc_read_reads_them_back(tmp_path):
    t = doc_tools(tmp_path)
    assert "designed docx" in t["doc_write"].invoke({"path": "r.docx", "content": SRC})
    assert "designed html" in t["doc_write"].invoke({"path": "r.html", "content": SRC, "theme": "violet"})
    assert "#6D28D9" in (tmp_path / "r.html").read_text() or "#6d28d9" in (tmp_path / "r.html").read_text().lower()
    assert "Summary" in t["doc_read"].invoke({"path": "r.docx"})


@pytest.mark.skipif(not pdf_available(), reason="Playwright/Chromium missing")
def test_pdf_has_cover_then_numbered_body(tmp_path):
    from pypdf import PdfReader
    t = doc_tools(tmp_path)
    assert "designed pdf" in t["doc_write"].invoke({"path": "r.pdf", "content": SRC})
    pages = PdfReader(str(tmp_path / "r.pdf")).pages
    assert len(pages) >= 2 and "Health Report" in pages[0].extract_text() and "Page 1" in pages[1].extract_text() and "Health Report" in pages[1].extract_text()
    assert "Uptime" in t["doc_read"].invoke({"path": "r.pdf"})


@pytest.mark.skipif(not shutil.which("pandoc"), reason="pandoc missing")
def test_falls_back_to_pandoc_when_the_design_engine_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr("atun.tools.richdoc.rich_available", lambda: "markdown")
    t = doc_tools(tmp_path)
    assert "created r.docx" in t["doc_write"].invoke({"path": "r.docx", "content": "# Plain\n\ntext"})
    assert "Plain" in t["doc_read"].invoke({"path": "r.docx"})
