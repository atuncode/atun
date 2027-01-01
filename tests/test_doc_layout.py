"""Layout faults seen in a real manual: a cover title off the page, frame labels cut at the foot of a page, an unreadable flow, English words."""
import io
import re

import pytest

from atun.tools import charts, richdoc

THEME = richdoc.THEMES["midnight"]


def test_cover_title_shrinks_so_the_longest_word_fits():
    assert richdoc.cover_title_size("Short title", "split") == 34
    assert richdoc.cover_title_size("Manual de administración", "split") < 34
    assert richdoc.cover_title_size("ADMINISTRACIÓN", "split") < richdoc.cover_title_size("Administración", "split")


def test_words_atun_adds_follow_the_language_of_the_text():
    assert richdoc.language({}, "el uso de la plataforma y los pagos para el vendedor con una cuenta") == "es"
    assert richdoc.language({}, "the use of the platform and the payments for this seller") == "en"
    assert richdoc.language({"lang": "fr"}, "the and of") == "fr"


def test_a_long_flow_wraps_and_a_short_one_does_not():
    size = lambda svg: tuple(int(v) for v in re.search(r'width="(\d+)" height="(\d+)"', svg).groups())
    long = charts.render_flow("One -> Two -> Three -> Four -> Five -> Six -> Seven -> Eight", THEME)
    assert size(long)[0] <= charts.FLOW_MAX_W and size(long)[1] > 150
    assert size(charts.render_flow("A -> B -> C", THEME))[1] < 100


@pytest.mark.skipif(not richdoc.pdf_available(), reason="Chromium not installed")
def test_in_the_pdf_the_title_is_inside_the_page_and_a_frame_label_moves_with_its_frame(tmp_path):
    from pypdf import PdfReader
    filler = "\n\n".join(f"Párrafo {i} de la guía para el uso de la plataforma." for i in range(22))
    md = ("---\ntitle: Manual de uso y administración\ncover: split\nheadings: caps\n---\n" + filler
          + '\n\n::: frame title="MARCOUNICO"\n' + "\n\n".join(["linea del marco"] * 14) + "\n:::\n")
    out = tmp_path / "d.pdf"
    richdoc.to_pdf(md, out, tmp_path, tmp_path)
    pages = [p.extract_text() for p in PdfReader(io.BytesIO(out.read_bytes())).pages]
    assert "administración" in pages[0]
    assert [("MARCOUNICO" in t, "linea del marco" in t) for t in pages[1:] if "MARCOUNICO" in t or "linea del marco" in t] == [(True, True)]
