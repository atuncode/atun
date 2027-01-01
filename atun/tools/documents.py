"""doc_read and doc_write: read Word/PDF/Excel/PowerPoint/OpenDocument/Markdown files as text, and create documents from Markdown
(docx, pdf, odt, html, rtf, epub) or tables (xlsx/csv) so the agent can write documentation, reports and spreadsheets."""
import csv
import io
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from langchain_core.tools import tool

from atun.runtime import deps
from atun.runtime.session import Session
from atun.tools.common import cut as _cut
from atun.tools.common import tool_error

PANDOC_OUT = {".docx": "docx", ".odt": "odt", ".html": "html", ".htm": "html", ".rtf": "rtf", ".epub": "epub", ".pptx": "pptx"}
PANDOC_IN = {".docx", ".odt", ".html", ".htm", ".rtf", ".epub", ".md", ".markdown", ".tex", ".rst"}


def read_document(f: Path, limit: int = 12000) -> str:
    ext = f.suffix.lower()
    if ext == ".pdf":
        exe = shutil.which("pdftotext")
        if exe:
            r = subprocess.run([exe, "-layout", str(f), "-"], capture_output=True, text=True, timeout=60)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout
        from pypdf import PdfReader
        return "\n".join((p.extract_text() or "") for p in PdfReader(str(f)).pages)
    if ext in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(str(f), read_only=True, data_only=True)
        wf = load_workbook(str(f), read_only=True)                     # formulas: a file never opened in Excel has no calculated values stored
        out: List[str] = []
        for ws, wsf in zip(wb.worksheets, wf.worksheets, strict=False):
            out.append(f"## sheet: {ws.title} ({ws.max_row} rows x {ws.max_column} cols)")
            for i, (row, frow) in enumerate(zip(ws.iter_rows(values_only=True), wsf.iter_rows(values_only=True), strict=False)):
                if i >= 200:
                    out.append("... (more rows)")
                    break
                out.append(" | ".join(str(fv) if c is None and isinstance(fv, str) and fv.startswith("=") else ("" if c is None else str(c)) for c, fv in zip(row, frow, strict=False)))
        return "\n".join(out)
    if ext == ".pptx":
        from pptx import Presentation
        out = []
        for n, slide in enumerate(Presentation(str(f)).slides, 1):
            out.append(f"## slide {n}")
            out.extend(sh.text_frame.text for sh in slide.shapes if getattr(sh, "has_text_frame", False) and sh.text_frame.text.strip())
        return "\n".join(out)
    if ext in PANDOC_IN and shutil.which("pandoc") and ext not in (".md", ".markdown"):
        r = subprocess.run(["pandoc", "-t", "markdown", "--wrap=none", str(f)], capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            return r.stdout
    if ext == ".docx":                              # no pandoc (or it failed): a .docx is a zip, never readable as plain text
        from docx import Document

        def cell_lines(cell) -> List[str]:                        # cards/callouts/stats are one-cell tables: .paragraphs alone misses them
            lines = [p.text for p in cell.paragraphs if p.text]
            for t in cell.tables:
                lines += [ln for row in t.rows for c in row.cells for ln in cell_lines(c)]
            return lines
        doc = Document(str(f))
        out = [p.text for p in doc.paragraphs if p.text]
        out += [ln for t in doc.tables for row in t.rows for c in row.cells for ln in cell_lines(c)]
        return "\n".join(out)
    return f.read_text(errors="replace")


def rows_from(content: str) -> List[list]:
    """A table from JSON (list of lists / list of objects) or CSV/TSV text."""
    text = content.strip()
    if text[:1] in "[{":
        data = json.loads(text)
        if data and isinstance(data[0], dict):
            keys = list(data[0].keys())
            return [keys] + [[r.get(k, "") for k in keys] for r in data]
        return [list(r) for r in data]
    try:
        dialect = csv.Sniffer().sniff(text.splitlines()[0], delimiters=",;\t|") if text else csv.excel
    except csv.Error:                                       # one column (no delimiter to find): plain CSV
        dialect = csv.excel
    return [row for row in csv.reader(io.StringIO(text), dialect)]


def write_document(f: Path, content: str, root: Optional[Path] = None, theme: str = "", _plain: bool = False,
                   ensure: Optional[Callable[[str], bool]] = None, allow: Optional[Callable[[Path], bool]] = None, template: str = "") -> str:
    """Create the file; returns what was made. Raises ValueError for unsupported types.
    .html/.pdf/.docx are designed by the rich engine (cover, cards, callouts, themes: see richdoc.py); pandoc is the fallback."""
    ext = f.suffix.lower()
    f.parent.mkdir(parents=True, exist_ok=True)
    if ext in (".html", ".htm", ".pdf", ".docx") and not _plain:
        from atun.tools import richdoc
        need_lib = richdoc.rich_available()                       # a Python library of the engine is missing: install it (ask/auto), then go on
        if need_lib and ensure:
            ensure(need_lib)
        if ext == ".pdf" and not richdoc.rich_available() and not richdoc.pdf_available() and ensure:
            ensure("chromium")
        note = ""
        try:
            designed = richdoc.write_rich(f, content, root or f.parent, theme, allow, template)
        except ValueError:
            raise                                         # DocError (bad chart data...): the model must see it, not get a plain fallback
        except Exception as e:                            # a bug in the layout engine triggered by this input: keep the content, simplified
            from atun.tools.common import tool_error
            first = tool_error(e, "document designer").split(" This is a failure")[0].removeprefix("error: ")
            try:
                designed = richdoc.write_rich(f, richdoc.flatten_directives(content), root or f.parent, theme, allow, template)
                note = (f" [NOTE: the designed layout failed on this input ({first}), so this is the content WITHOUT cards, charts and callouts. "
                        f"Fix the markup (shorten or simplify the block that fails) and call doc_write again with overwrite=true for the full design]")
            except ValueError:
                raise
            except Exception:
                if not shutil.which("pandoc"):
                    raise ValueError(f"cannot design {ext}: {first}. Simplify the markup, or write the document with run_code (python-docx).") from e
                return write_document(f, content, root, theme, _plain=True, ensure=ensure, allow=allow, template=template) + f" [WARNING: the design engine failed ({first}), so this is plain output]"
        if designed:
            return designed + note
        if ext == ".pdf":                                    # no Chromium: a designed DOCX through LibreOffice keeps the layout
            via = _pdf_via_office(f, content, root or f.parent, theme, allow, template)
            if via:
                return via
            if not shutil.which("pandoc"):
                raise ValueError("cannot create a PDF here: it needs Chromium (run `atun setup`, or ./install.sh --browser), or LibreOffice "
                                 "(`atun setup --all`), or pandoc with LibreOffice. Meanwhile write the .docx or .html, which need nothing extra.")
    if ext in (".odt", ".rtf", ".epub", ".pptx") and not shutil.which("pandoc") and ensure:
        ensure("pandoc")
    if ext in (".xlsx", ".xlsm"):
        from atun.tools import sheet
        return sheet.build(sheet.parse(content), f)
    if ext == ".csv":
        with open(f, "w", newline="") as fh:
            csv.writer(fh).writerows(rows_from(content))
        return "csv file"
    if ext in (".md", ".markdown", ".txt", ".rst"):
        f.write_text(content)
        return "text file"
    if ext != ".pdf" and ext not in PANDOC_OUT:
        raise ValueError(f"unsupported type {ext}; use .docx .pdf .odt .html .rtf .epub .pptx .xlsx .csv .md")
    pandoc = shutil.which("pandoc")
    if not pandoc:
        raise ValueError("pandoc is not installed; cannot create " + ext)
    if ext == ".pdf":
        office = shutil.which("soffice") or shutil.which("libreoffice")
        with tempfile.TemporaryDirectory() as td:
            docx = Path(td) / (f.stem + ".docx")
            subprocess.run([pandoc, "-f", "markdown", "-o", str(docx)], input=content, text=True, check=True, timeout=120)
            if office:
                subprocess.run([office, "--headless", "--convert-to", "pdf", "--outdir", td, str(docx)], capture_output=True, timeout=180)
                made = Path(td) / (f.stem + ".pdf")
                if made.exists():
                    shutil.copy(made, f)
                    return "pdf (via Word and LibreOffice)"
            proc = subprocess.run([pandoc, "-f", "markdown", "-o", str(f)], input=content, text=True, capture_output=True, timeout=120)
            if proc.returncode != 0:
                raise ValueError("cannot make a PDF here: " + (proc.stderr or "no LibreOffice or LaTeX")[:200])
            return "pdf"
    if ext in PANDOC_OUT:
        proc2 = subprocess.run([pandoc, "-f", "markdown", "-o", str(f), "--standalone"] if ext in (".html", ".htm") else [pandoc, "-f", "markdown", "-o", str(f)],
                           input=content, text=True, capture_output=True, timeout=120)
        if proc2.returncode != 0:
            raise ValueError(proc2.stderr[:300])
        return PANDOC_OUT[ext] + " document"
    raise ValueError(f"unsupported type {ext}; use .docx .pdf .odt .html .rtf .epub .pptx .xlsx .csv .md")


DESIGNED = (".docx", ".pdf", ".html", ".htm")


def lint_markup(markup: str, f: Path, root: Path, allow: Optional[Callable[[Path], bool]] = None) -> List[str]:
    from atun.tools.richdoc import lint
    try:
        return lint(markup, f.parent, root, allow)
    except Exception:                                      # a checker must never turn a written document into an error
        return []


def keep_source(sess: Session, f: Path, markup: str) -> str:
    """Save the markup a designed document was built from under .atun/docsrc/ and return its project path ('' when it cannot be saved).
    One source per document: regenerating updates it in place, and outputs built from the same markup (x.docx, x.pdf) share it."""
    folder = sess.root / ".atun" / "docsrc"

    def under(rel: str) -> bool:
        return rel.startswith(".atun/docsrc/") and (sess.root / rel).is_file()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        mine = (sess.artifacts.get(sess.rel(f)) or {}).get("source", "")
        if under(mine):                                           # this document was made before: update its source
            (sess.root / mine).write_text(markup)
            return mine
        for a in sess.artifacts.values():                         # another output of the very same markup
            other = a.get("source", "")
            if under(other) and (sess.root / other).read_text(errors="replace") == markup:
                return other
        base = re.sub(r"[^A-Za-z0-9_.-]+", "__", sess.rel(f.with_suffix("")))
        n, target = 0, folder / f"{base}.md"
        while target.exists() and target.read_text(errors="replace") != markup:
            n += 1
            target = folder / f"{base}-{n}.md"
        target.write_text(markup)
        return sess.rel(target)
    except OSError:
        return ""


def _pdf_via_office(f: Path, content: str, root: Path, theme: str, allow: Optional[Callable[[Path], bool]] = None, template: str = "") -> str:
    """Designed DOCX -> PDF with LibreOffice (no Chromium needed). '' when LibreOffice is not there or fails."""
    office = shutil.which("soffice") or shutil.which("libreoffice")
    if not office:
        return ""
    from atun.tools.richdoc import rich_available, to_docx
    if rich_available():
        return ""
    with tempfile.TemporaryDirectory() as td:
        docx = Path(td) / (f.stem + ".docx")
        try:
            to_docx(content, docx, root, root, theme, allow, template)
            subprocess.run([office, "--headless", "--convert-to", "pdf", "--outdir", td, str(docx)], capture_output=True, timeout=240)
        except Exception:
            return ""
        made = Path(td) / (f.stem + ".pdf")
        if not made.exists():
            return ""
        shutil.copy(made, f)
    return "designed pdf (via a designed Word document and LibreOffice)"


def approve_write(sess: Session, f: Path, path: str, what: str) -> str:
    """'' when creating `f` may go ahead (permission rules, mode, user approval); otherwise the refusal text for the model."""
    rule = sess.policy.decide("Edit", sess.rel(f), str(f))
    if rule == "deny":
        return f"DENIED by a permission rule: writing {sess.rel(f)} is not allowed."
    mode = "manual" if sess.policy.locked else sess.mode
    if rule == "ask" or (mode == "manual" and rule != "allow"):
        ok = sess.confirm_edit(path, what) if sess.confirm_edit else sess.allow_mutating
        if not ok:
            return "USER DECLINED this file. Do not retry it; ask what they want instead."
    return ""


def make_document_tools(sess: Session, hooked) -> list:
    def source_of(path: str, content: str, source: str) -> Tuple[str, str]:
        """(markup, the project path it came from or ''): the text to build the document from."""
        if source:
            if content:
                raise ValueError("give either content or source, not both: source is the project file to build the document from")
            sf = sess.resolve(source)
            if sess.policy.decide("Read", sess.rel(sf), str(sf)) == "deny":
                raise ValueError(f"reading {sess.rel(sf)} is not allowed by a permission rule")
            if not sf.is_file():
                raise ValueError(f"source {source} is not a file")
            return sf.read_text(errors="replace"), sess.rel(sf)
        if not content.strip():
            raise ValueError("nothing to write: pass content, or source=<a project file>")
        return content, ""

    @tool
    @hooked
    def doc_read(path: str, max_chars: int = 12000) -> str:
        """Read a Word, PDF, Excel, PowerPoint, OpenDocument, EPUB, HTML or Markdown file as text (tables become rows). Use it for any non-code document the user mentions. For a document made in this session the answer says which source file it was built from: edit that."""
        try:
            f = sess.resolve(path)
            if sess.policy.decide("Read", sess.rel(f), str(f)) == "deny":
                return f"DENIED by a permission rule: reading {sess.rel(f)} is not allowed."
            if not f.is_file():
                return f"error: {path} is not a file"
            text = read_document(f)
            art = sess.artifacts.get(sess.rel(f)) or {}
            note = (f"[built from {art['source']}: to revise it edit that file, then doc_write(path='{sess.rel(f)}', source='{art['source']}', overwrite=true)]\n"
                    if art.get("source") and art["source"] != sess.rel(f) else "")
            return note + _cut(text, max(1000, min(max_chars, 60000))) + (f"\n[{len(text):,} characters total]" if len(text) > max_chars else "")
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:300]}"

    @tool
    @hooked
    def doc_write(path: str, content: str = "", overwrite: bool = False, theme: str = "", source: str = "", template: str = "") -> str:
        """Create a document. .pdf/.docx/.html are DESIGNED (cover page, header/footer, contents, cards, callouts, icons, colours) from Markdown with front matter and ::: blocks; .odt/.rtf/.epub/.pptx plain from Markdown; .xlsx/.csv from CSV text or JSON rows. SPREADSHEETS: write real values (12.5, 30%, $1,200, 2026-03-01, =SUM(B2:B9)): they become typed cells with formats, a styled header, filter, frozen row; several sheets with lines `## Sheet: Name` in CSV or JSON {\"sheets\":[{\"name\",\"records\":[{..}],\"totals\":true,\"formats\":{\"Price\":\"currency\"},\"chart\":{\"type\":\"bar|line|pie\",\"x\":\"Month\",\"y\":[\"Sales\"]}}]}; formulas are recalculated and errors (#REF!, #DIV/0!) are reported as WARNINGS. Never overwrites unless overwrite=true. Check it with doc_read.
TO REVISE A DOCUMENT you made earlier (the user asks for corrections, "make it better", a front page, more diagrams): do NOT start over or retype it. Read its source markdown (it is in the session's document list), change it with edit_file, then regenerate every output with doc_write(path='report.docx', source='report.md', overwrite=true) and again for the .pdf. `source` = a project file holding the markup, used instead of content.
A FRONT PAGE, a LOGO and an INDEX OF CONTENTS are options of the SAME document, never separate files or a website: put them in the front matter, which also gives the cover. Without front matter the first `# Heading` becomes the cover title, and 5+ sections get a contents list automatically.
These are all the styling options: do not read atun's own code looking for more.\nFront matter: ---\ntitle: ..\nsubtitle: ..\nauthor: ..\ndate: ..\nlabel: Technical report\ntemplate: ..\nlogo: path/to/logo.png\ntoc: true\n---
LOOK: do NOT make every document look alike. Pick a `template` (also an argument of this tool) that fits the document, then override single choices in the front matter. Templates: report (classic gradient cover), executive (split cover, flat cards, midnight/gold: decisions), proposal (banded cover, filled cards, corporate blue: clients), memo (no cover page, title block, serif, compact: internal notes), technical (minimal cover, outlined cards, CAPS section heads, grid tables: engineering), paper (centered cover, classic serif, airy: formal/academic), creative (split cover, violet, filled cards, vivid charts: pitches), runbook (title block, outlined cards, green: operations/how-to). Options, all combinable, same result in .pdf .docx .html: theme: ocean forest sunset slate violet graphite midnight rose emerald corporate mono; cover: gradient band split minimal centered inline none; cards: soft outline filled flat minimal; headings: underline bar plain caps; font: sans serif classic modern; tables: striped lines grid; density: compact normal airy; color: "#1007A0" and accent: "#FFB81C" give the cover and headings brand colours (theme only takes the names above); lang: es|en|pt|fr|de sets the language of "Contents" and "Page" (detected from the text otherwise); logo_box: false removes the white box behind a logo on the split cover; palette (chart colours): brand mono vivid pastel earth cool warm contrast gray; a chart takes `palette=` and `look=clean|minimal|sharp|bold`, a flow takes `look=rounded|sharp|pill|outline`.
Blocks (close each with a line :::): `::: card icon=rocket color=blue title="Fast"`, `::: grid cols=3` holding cards or `::: stat value="99.9%" label="Uptime" color=green icon=check`, `::: callout type=info|tip|warning|danger|success title="Note"`, `::: frame title="Architecture"` (diagrams, code, images), `::: pagebreak`. Charts: `::: chart type=bar|stacked|hbar|line|area|pie|donut title="Revenue" unit="$"` with rows `label, value[, value2]` (optional header row naming series). Flow diagrams: `::: flow dir=LR` with lines like `Client -> API: https -> Database`. Charts, flows, markdown tables and images can sit INSIDE cards, frames and grid cells (a table or chart in a card is how to show data with a title and an accent). Images: ![alt](path) are embedded in the DOCX, PDF and HTML exactly where you write them, with the alt text as a caption (png, jpg, gif, svg; the path may be relative to the project or the document, or absolute, in the project or in a folder the user allowed; a PNG diagram goes in a frame; draw an architecture diagram first with the `diagram` tool, kind=imports draws the project's own packages from the code, then embed the .png). The result lists WARNINGS (unknown icon, missing image, unclosed block): fix them. Icons: rocket shield lock chart database server cloud code users globe zap check alert info lightbulb target clock mail file search settings book link dollar cpu terminal trending star heart flag, or any emoji. Colors: blue green red amber purple teal gray. Make real, rich documents: cover, summary stats, a grid of cards, callouts for risks, tables for data. NEVER draw diagrams as ASCII art (┌──┐ │ box characters): long runs of repeated characters make the model loop and get cut off; use `::: flow`, a chart, a table or the `diagram` tool. For a very long document write it in parts (several sections per call, then more) instead of one huge call."""
        if sess.plan_only:
            return "plan mode: writing is disabled. Describe the document you would write instead."
        try:
            markup, src = source_of(path, content, source)
            f = sess.resolve(path, "write")
            if f.exists() and not overwrite:
                if sess.rel(f) in sess.artifacts:                  # the agent's own earlier output: say exactly how to regenerate it
                    return (f"REFUSED: {sess.rel(f)} already exists: you made it earlier in this session. To regenerate it from its source call doc_write again "
                            f"with the same arguments plus overwrite=true.")
                return f"REFUSED: {sess.rel(f)} already exists and is not something you made in this session. Pick another name, or pass overwrite=true if the user asked to replace it."
            refusal = approve_write(sess, f, path, f"(new document, {len(markup)} characters of {f.suffix})")
            if refusal:
                return refusal
            sess.before_mutation()
            existed = f.exists()
            made = write_document(f, markup, sess.root, theme, ensure=lambda key: deps.ensure(sess, key), allow=lambda p: sess.reachable(p), template=template)
            sess.mark_read(f)
            if not existed:
                sess.edits.append((sess.rel(f), None))                    # undo_last_edit removes it
            if not src and f.suffix.lower() in DESIGNED:                  # keep the markup: a later "make it better" starts from it, not from nothing
                src = keep_source(sess, f, markup)
            sess.note_artifact(f, ("designed " if f.suffix.lower() in DESIGNED else "") + f.suffix.lstrip(".") + " document", source=src, tool="doc_write",
                               built_from=markup if src else "")
            sess.log("doc_write", path=path, kind=f.suffix, bytes=f.stat().st_size)
            warnings = lint_markup(markup, f, sess.root, lambda p: sess.reachable(p)) if f.suffix.lower() in DESIGNED else []
            if f.suffix.lower() in (".xlsx", ".xlsm"):
                from atun.tools import sheet
                warnings = sheet.check(f)
            return (f"created {sess.rel(f)}: {made}, {f.stat().st_size:,} bytes" + (f" (built from {src})" if src else "")
                    + (("\n[WARNINGS: " + "; ".join(warnings) + ". Fix the source (edit it) and call doc_write again with overwrite=true.]") if warnings else ""))
        except ValueError as e:                               # the document source or the environment is the problem: the message says what to change
            return f"error: {str(e)[:500]}"
        except Exception as e:
            return tool_error(e, "doc_write")

    return [doc_read, doc_write]
