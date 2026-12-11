"""A picture written in a document ends up IN the document (DOCX, PDF, HTML), where it was written, however its path is spelled, and an image
that cannot be embedded is reported loudly instead of silently skipped."""
import struct
import zlib

import pytest

from atun.runtime.session import Session
from atun.tools import richdoc
from atun.tools.registry import make_tools
from atun.ui.transcript import summarize


def make_png(w=120, h=60, rgb=(200, 40, 40)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100" viewBox="0 0 200 100"><rect width="200" height="100" fill="#0b5fa5"/><text x="20" y="60" fill="white">atun</text></svg>'


def tools_of(s):
    return {t.name: t for t in make_tools(s)}


def docx_story(path):
    """The document as a list: ('text', ...) for paragraphs and ('picture', width_cm) for pictures, in order."""
    from docx import Document
    d = Document(str(path))
    out = []
    for p in d.paragraphs:
        if p._p.xpath(".//w:drawing"):
            out.append("PICTURE")
        elif p.text.strip():
            out.append(p.text.strip())
    return d, out


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    (p / "fig.png").write_bytes(make_png())
    return p


def test_a_png_is_in_the_docx_where_it_was_written_with_its_caption(proj):
    t = tools_of(Session(root=proj, mode="auto"))
    out = t["doc_write"].invoke({"path": "a.docx", "content": "# T\n\nBefore the picture.\n\n![The architecture](fig.png)\n\nAfter the picture.\n"})
    assert "created a.docx" in out and "WARNINGS" not in out
    d, story = docx_story(proj / "a.docx")
    assert len(d.inline_shapes) == 1 and story[story.index("PICTURE") - 1] == "Before the picture." and story[story.index("PICTURE") + 1] == "The architecture"
    assert story[story.index("PICTURE") + 2] == "After the picture."                                 # before, picture, caption, after: in order
    assert d.inline_shapes[0]._inline.graphic.graphicData.pic is not None
    assert d.part.related_parts and any(p.content_type == "image/png" and p.blob == (proj / "fig.png").read_bytes() for p in d.part.package.parts)


def test_several_pictures_in_one_block_keep_their_order(proj):
    (proj / "two.png").write_bytes(make_png(80, 80, (10, 120, 60)))
    t = tools_of(Session(root=proj, mode="auto"))
    t["doc_write"].invoke({"path": "b.docx", "content": "# T\n\nfirst words\n\n![one](fig.png)\n\nmiddle words\n\n![two](two.png)\n\nlast words\n"})
    d, story = docx_story(proj / "b.docx")
    assert len(d.inline_shapes) == 2
    assert [s for s in story if s in ("first words", "PICTURE", "middle words", "last words")] == ["first words", "PICTURE", "middle words", "PICTURE", "last words"]


def test_pictures_inside_frames_and_cards_fit_their_box_and_tall_ones_fit_the_page(proj):
    (proj / "tall.png").write_bytes(make_png(100, 400))
    md = ('# T\n\n::: frame title="Architecture"\n![in frame](fig.png)\n:::\n\n::: grid cols=2\n::: card title="A"\n![in card](fig.png)\n:::\n::: card title="B"\ntext\n:::\n:::\n\n![tall](tall.png)\n')
    t = tools_of(Session(root=proj, mode="auto"))
    assert "WARNINGS" not in t["doc_write"].invoke({"path": "c.docx", "content": md})
    d, _ = docx_story(proj / "c.docx")
    assert len(d.inline_shapes) == 3
    for shape in d.inline_shapes:
        assert shape.width.cm <= 15.7 and shape.height.cm <= 21.1                                      # never wider than the page text or taller than a page
    assert round(d.inline_shapes[2].height.cm, 1) == 21.0 and round(d.inline_shapes[2].width.cm, 1) == 5.2       # 100x400 px: shrunk, proportions kept


def test_an_svg_becomes_a_picture_in_the_docx(proj):
    pytest.importorskip("cairosvg")
    (proj / "d.svg").write_text(SVG)
    t = tools_of(Session(root=proj, mode="auto"))
    assert "WARNINGS" not in t["doc_write"].invoke({"path": "s.docx", "content": "# T\n\n![drawing](d.svg)\n"})
    d, story = docx_story(proj / "s.docx")
    assert len(d.inline_shapes) == 1 and "PICTURE" in story


# ------------------------------------------------------------------ the transcript scenario: files outside the project, in a folder the user allowed
def test_an_image_outside_the_project_is_embedded_when_its_folder_was_allowed_and_reported_when_not(tmp_path):
    proj, shared = tmp_path / "proj", tmp_path / "shared"
    proj.mkdir()
    shared.mkdir()
    (shared / "diagram.png").write_bytes(make_png())
    md = f"# T\n\nText.\n\n![The diagram]({shared}/diagram.png)\n"
    s = Session(root=proj, mode="auto")
    s.confirm_path = lambda *a: "deny"                                                                    # nobody to allow it
    t = tools_of(s)
    out = t["doc_write"].invoke({"path": "x.docx", "content": md})
    assert "WARNINGS" in out and "OUTSIDE the project" in out and "diagram.png" in out and "cp <file> ./docs/" in out and "/allow" in out
    d, story = docx_story(proj / "x.docx")
    assert len(d.inline_shapes) == 0 and any("[image not embedded:" in line for line in story)             # a visible note in the document, not a silent gap
    s.grant(shared, {"read"})                                                                             # the user allowed that folder
    out2 = t["doc_write"].invoke({"path": "x.docx", "content": md, "overwrite": True})
    assert "WARNINGS" not in out2
    d2, story2 = docx_story(proj / "x.docx")
    assert len(d2.inline_shapes) == 1 and "[image not embedded" not in " ".join(story2)


def test_the_exact_scenario_documents_and_sources_in_an_allowed_parent_folder(tmp_path):
    proj, parent = tmp_path / "parent" / "proj", tmp_path / "parent"
    proj.mkdir(parents=True)
    (parent / "atun_architecture_diagram.png").write_bytes(make_png(300, 200))
    (parent / "final.md").write_text(f"# Architecture\n\n## Overview\n\nText.\n\n::: frame title=\"System\"\n![Architecture]({parent}/atun_architecture_diagram.png)\n:::\n")
    s = Session(root=proj, mode="auto")
    s.grant(parent, {"read", "write"})                                                                    # "[a]lways" for /atun/ in the transcript
    t = tools_of(s)
    out = t["doc_write"].invoke({"path": str(parent / "final.docx"), "source": str(parent / "final.md")})
    assert "created" in out and "WARNINGS" not in out
    d, story = docx_story(parent / "final.docx")
    assert len(d.inline_shapes) == 1 and "Overview" in story                                               # the picture is inside the frame (a table cell)
    frame = next(t.cell(0, 0) for t in d.tables if t.cell(0, 0)._tc.xpath(".//w:drawing"))               # (the first table is the cover page)
    assert "SYSTEM" in frame.text and "Architecture" in frame.text                                          # titled frame, picture, caption


def test_resolve_image_says_why(tmp_path):
    proj, other = tmp_path / "proj", tmp_path / "other"
    proj.mkdir()
    other.mkdir()
    (proj / "ok.png").write_bytes(make_png())
    (proj / "notes.txt").write_text("x")
    (other / "o.png").write_bytes(make_png())
    r = richdoc.resolve_image
    assert r("ok.png", proj, proj) == ((proj / "ok.png").resolve(), "")
    assert r(str(proj / "ok.png"), other, proj)[1] == "" and r("sub/../ok.png", proj, proj)[1] == ""
    assert r("nope.png", proj, proj) == (None, "missing") and r("notes.txt", proj, proj) == (None, "type")
    assert r(str(other / "o.png"), proj, proj) == (None, "outside")
    assert r(str(other / "o.png"), proj, proj, allow=lambda p: True)[1] == ""
    assert r(str(other / "o.png"), proj, proj, allow=lambda p: False)[1] == "outside"
    assert r("https://x.org/a.png", proj, proj) == (None, "remote")
    assert r("../other/o.png", proj, proj)[1] == "outside"                                                 # a relative spelling does not get around the rule


def test_html_embeds_allowed_outside_images_and_leaves_remote_ones(tmp_path):
    proj, shared = tmp_path / "proj", tmp_path / "shared"
    proj.mkdir()
    shared.mkdir()
    (shared / "d.png").write_bytes(make_png())
    md = f"# T\n\n![a]({shared}/d.png)\n\n![b](https://example.org/x.png)\n"
    assert "data:image/png;base64," not in richdoc.to_html(md, proj, proj)
    h = richdoc.to_html(md, proj, proj, allow=lambda p: True)
    assert "data:image/png;base64," in h and 'src="https://example.org/x.png"' in h


@pytest.mark.skipif(not richdoc.pdf_available(), reason="Playwright/Chromium missing")
def test_the_pdf_contains_the_picture_too(proj):
    pypdf = pytest.importorskip("pypdf")
    t = tools_of(Session(root=proj, mode="auto"))
    out = t["doc_write"].invoke({"path": "p.pdf", "content": "# T\n\nIntro.\n\n::: frame title=\"Figure\"\n![The architecture](fig.png)\n:::\n"})
    assert "created p.pdf" in out and "WARNINGS" not in out
    pages = pypdf.PdfReader(str(proj / "p.pdf")).pages
    assert any(len(list(pg.images)) >= 1 for pg in pages)


# ------------------------------------------------------------------ the diagram tool can draw the PNG on a machine with no converter installed
def test_the_diagram_tool_makes_a_png_without_rsvg_or_inkscape(tmp_path, monkeypatch):
    pytest.importorskip("cairosvg")
    from atun.tools.diagrams import render
    monkeypatch.setattr(render.shutil, "which", lambda name: None)                                        # nothing installed: the situation on the server
    s = Session(root=tmp_path, mode="auto")
    spec = '{"title": "T", "nodes": [{"id": "a", "label": "Agent"}, {"id": "b", "label": "Tools"}], "edges": [{"from": "a", "to": "b", "label": "calls"}]}'
    out = tools_of(s)["diagram"].invoke({"path": "arch.png", "spec": spec})
    assert out.startswith("drew arch.png"), out
    assert (tmp_path / "arch.png").read_bytes().startswith(b"\x89PNG") and (tmp_path / "arch.png").stat().st_size > 2000
    assert s.artifacts["arch.png"]["tool"] == "diagram"
    t = tools_of(s)
    assert "WARNINGS" not in t["doc_write"].invoke({"path": "arch.docx", "content": "# Doc\n\n![System architecture](arch.png)\n"})
    d, _ = docx_story(tmp_path / "arch.docx")
    assert len(d.inline_shapes) == 1                                                                      # the picture the tool drew is in the document


def test_a_skipped_image_shows_on_the_step_line_for_the_user_and_the_model():
    out = "created a.docx: designed docx, 30,000 bytes\n[WARNINGS: image file(s) ['x.png'] exist but are OUTSIDE the project. Fix the markup.]"
    ok, line, _ = summarize("doc_write", out)
    assert ok and "created a.docx" in line and "⚠" in line and "OUTSIDE the project" in line
    assert "⚠" not in summarize("doc_write", "created a.docx: designed docx, 30,000 bytes")[1]
