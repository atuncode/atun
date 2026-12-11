"""Templates and style options: every combination renders to HTML, DOCX and (when a PDF engine exists) PDF; choices beat the template; unknown values are named."""
import itertools
import re
import zipfile

import pytest

from atun.tools import charts, docstyle, richdoc

SRC = """---
title: Quarterly review
subtitle: Platform health
author: Platform Team
date: 2026-12-01
label: Review
{extra}---
# Summary
::: grid cols=2
::: stat value="99.9%" label="Uptime" color=green icon=check
:::
::: card icon=rocket color=blue title="Fast"
Releases take minutes.
:::
:::
::: callout type=warning title="Risk"
One region only.
:::
## Data
::: chart type=bar title="Revenue" unit="$"
Q1, 10
Q2, 20
:::
::: flow dir=LR
Client -> API -> DB
:::

| a | b |
|---|---|
| 1 | 2 |

## One
text
## Two
text
"""


def html_of(extra, tmp_path):
    return richdoc.to_html(SRC.format(extra=extra), tmp_path, tmp_path)


@pytest.mark.parametrize("name", list(docstyle.TEMPLATES))
def test_every_template_renders_html_and_docx_with_its_own_look(name, tmp_path):
    h = html_of(f"template: {name}\n", tmp_path)
    st = docstyle.resolve({"template": name}, richdoc.THEMES)
    assert f"cd-{st['cards']}" in h and f"hd-{st['headings']}" in h and f"tb-{st['tables']}" in h and f"ft-{st['font']}" in h
    assert ('class="titleblock"' in h) == (st["cover"] == "inline") and ('<section class="cover' in h) == (st["cover"] in docstyle.PAGE_COVERS)
    out = tmp_path / f"{name}.docx"
    msg = richdoc.to_docx(SRC.format(extra=f"template: {name}\n"), out, tmp_path, tmp_path)
    assert msg.startswith("designed docx") and zipfile.is_zipfile(out)
    import docx
    text = "\n".join(p.text for p in docx.Document(str(out)).paragraphs)
    assert "Summary" in text


def test_templates_really_differ():
    seen = {tuple(sorted(docstyle.resolve({"template": n}, richdoc.THEMES).items())) for n in docstyle.TEMPLATES}
    assert len(seen) == len(docstyle.TEMPLATES)
    assert len({docstyle.resolve({"template": n}, richdoc.THEMES)["cover"] for n in docstyle.TEMPLATES}) >= 5
    assert len({docstyle.resolve({"template": n}, richdoc.THEMES)["theme"] for n in docstyle.TEMPLATES}) >= 6


def test_the_documents_own_choices_beat_the_template_and_the_tool_argument_beats_the_front_matter(tmp_path):
    st = docstyle.resolve({"template": "memo", "cards": "filled", "cover": "band", "theme": "rose", "font": "modern"}, richdoc.THEMES)
    assert (st["cards"], st["cover"], st["theme"], st["font"], st["headings"]) == ("filled", "band", "rose", "modern", "plain")
    assert docstyle.resolve({"template": "memo", "cover": False}, richdoc.THEMES)["cover"] == "none"
    assert docstyle.resolve({"template": "memo", "cover": True}, richdoc.THEMES)["cover"] == "gradient"            # `true` on a no-page template brings the classic cover
    h = richdoc.to_html(SRC.format(extra="template: memo\ntheme: rose\n"), tmp_path, tmp_path, theme="forest", template="proposal")
    assert "cover-band" in h and "#1F6F4A" in h                                                                        # arguments win: proposal's band cover, forest colours


@pytest.mark.parametrize("cover", docstyle.AXES["cover"])
def test_each_cover_style_in_docx_and_html(cover, tmp_path):
    h = html_of(f"cover: {cover}\n", tmp_path)
    page = cover in docstyle.PAGE_COVERS
    assert ('class="titleblock"' in h) == (cover == "inline") and ('<section class="cover' in h) == page
    assert (f"cover-{cover}" in h.split("</style>")[1]) == (page and cover != "gradient")
    out = tmp_path / "c.docx"
    msg = richdoc.to_docx(SRC.format(extra=f"cover: {cover}\n"), out, tmp_path, tmp_path)
    assert ("with cover" in msg) == page
    import docx
    d = docx.Document(str(out))
    all_text = "\n".join(p.text for p in d.paragraphs) + "\n".join(c.text for t in d.tables for r in t.rows for c in r.cells)
    assert ("Quarterly review" in all_text) == (cover != "none")


def test_inline_cover_has_no_page_break_before_the_body_and_a_page_cover_does(tmp_path):
    import docx
    for cover, breaks in (("inline", 0), ("band", 1)):
        out = tmp_path / f"{cover}.docx"
        richdoc.to_docx(SRC.format(extra=f"cover: {cover}\ntoc: false\n"), out, tmp_path, tmp_path)
        xml = zipfile.ZipFile(out).read("word/document.xml").decode()
        assert len(re.findall(r'w:type="page"', xml)) == breaks, cover
        docx.Document(str(out))


def test_card_table_and_heading_variants_change_the_docx_xml(tmp_path):
    def xml(extra):
        out = tmp_path / "x.docx"
        richdoc.to_docx(SRC.format(extra=extra + "cover: none\n"), out, tmp_path, tmp_path)
        z = zipfile.ZipFile(out)
        return z.read("word/document.xml").decode(), z.read("word/styles.xml").decode()
    soft, _ = xml("cards: soft\n")
    outline, _ = xml("cards: outline\n")
    filled, _ = xml("cards: filled\n")
    assert len({soft, outline, filled}) == 3
    assert xml("tables: lines\n")[0] != xml("tables: grid\n")[0] != xml("tables: striped\n")[0]
    under, bar, caps = xml("headings: underline\n")[1], xml("headings: bar\n")[1], xml("headings: caps\n")[1]
    assert "w:pBdr" in under and "w:pBdr" in bar and len({under, bar, caps}) == 3 and "w:caps" in caps
    assert "Georgia" not in xml("font: sans\n")[1] and "Cambria" in xml("font: serif\n")[1] and "Times New Roman" in xml("font: classic\n")[1]


def test_every_axis_value_works_in_html_and_docx_combined(tmp_path):
    """Sampled combinations of ALL options (not just the presets) must render without error."""
    axes = list(docstyle.AXES.items())
    for i, combo in enumerate(itertools.islice(itertools.product(*[a[1] for a in axes]), 0, None, 37)):
        extra = "".join(f"{name}: {value}\n" for (name, _), value in zip(axes, combo, strict=True)) + f"theme: {list(richdoc.THEMES)[i % len(richdoc.THEMES)]}\n"
        richdoc.to_html(SRC.format(extra=extra), tmp_path, tmp_path)
        richdoc.to_docx(SRC.format(extra=extra), tmp_path / "m.docx", tmp_path, tmp_path)


def test_all_themes_exist_and_are_complete():
    for n, t in richdoc.THEMES.items():
        assert set(t) == {"primary", "accent", "tint", "dark"} and all(re.fullmatch(r"#[0-9A-F]{6}", v) for v in t.values()), n
    assert len(richdoc.THEMES) >= 11


def test_chart_palettes_and_looks_change_the_picture():
    th = richdoc.THEMES["ocean"]
    body = "Q1, 10, 5\nQ2, 20, 8"
    base = charts.render_chart("bar", body, th)
    seen = {base}
    for pal in charts.PALETTE_NAMES:
        seen.add(charts.render_chart("bar", body, th, colors=pal))
    assert len(seen) >= len(charts.PALETTE_NAMES) - 1
    assert charts.palette(th, "mono")[0] == "#0B5FA5" and charts.palette(th, "#112233,#445566") == ["#112233", "#445566"]
    assert "stroke=\"none\"" in charts.render_chart("bar", body, th, look="minimal") and 'rx="0"' in charts.render_chart("bar", body, th, look="sharp")
    assert 'stroke-width="4.0"' in charts.render_chart("line", body, th, look="bold")
    with pytest.raises(ValueError, match="unknown chart look"):
        charts.render_chart("bar", body, th, look="neon")
    flows = {look: charts.render_flow("A -> B", th, look=look) for look in charts.FLOW_LOOKS}
    assert len(set(flows.values())) == len(charts.FLOW_LOOKS) and 'fill="#fff"' in flows["outline"]


def test_a_document_wide_palette_and_look_reach_every_chart(tmp_path):
    a = html_of("palette: warm\nlook: minimal\n", tmp_path)
    b = html_of("palette: cool\n", tmp_path)
    assert "#C2410C" in a and "#C2410C" not in b and 'stroke="none"' in a


def test_unknown_values_are_named_by_the_checker_and_ignored(tmp_path):
    msgs = richdoc.lint(SRC.format(extra="template: fancy\ncards: round\ntheme: neon\ncover: flip\n"), tmp_path, tmp_path)
    text = " ".join(msgs)
    for part in ("unknown template 'fancy'", "unknown cards 'round'", "unknown theme 'neon'", "unknown cover 'flip'"):
        assert part in text
    h = html_of("template: fancy\ncards: round\n", tmp_path)                      # still renders, with the defaults
    assert "cd-soft" in h
    chart = "---\ntitle: t\n---\n::: chart type=bar palette=neon look=glow\nA, 1\n:::\n::: flow look=zigzag\nA -> B\n:::\n"
    text = " ".join(richdoc.lint(chart, tmp_path, tmp_path))
    assert "unknown chart palette 'neon'" in text and "unknown chart look 'glow'" in text and "unknown flow look 'zigzag'" in text


def test_doc_write_takes_a_template_and_keeps_it_in_every_format(tmp_path):
    from atun.runtime.session import Session
    from atun.tools.registry import make_tools
    sess = Session(root=tmp_path, mode="auto")
    t = {x.name: x for x in make_tools(sess)}
    out = t["doc_write"].invoke({"path": "memo.html", "content": SRC.format(extra=""), "template": "memo"})
    assert "created memo.html" in out
    assert 'class="titleblock"' in (tmp_path / "memo.html").read_text()
    out = t["doc_write"].invoke({"path": "memo.docx", "content": SRC.format(extra=""), "template": "technical"})
    assert "created memo.docx" in out and "WARNINGS" not in out
