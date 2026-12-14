"""Spreadsheets that look made by a person: typed cells, several sheets, styled headers, filters, totals, charts, and a check after writing.

Input for doc_write(*.xlsx) is any of:
  * CSV/TSV text (one sheet); several sheets with lines `## Sheet: Name` between the blocks;
  * JSON rows (list of lists or of objects);
  * JSON {"sheets": [{"name": "Sales", "records": [...] | "rows": [[...]], "formats": {"Price": "currency"}, "totals": true,
                      "chart": {"type": "bar", "title": "Sales", "x": "Month", "y": ["Revenue"]}}, ...]}  (or {"Name": rows, ...}).
Text that is really a number, percentage, currency amount or ISO date becomes one (the cell is then sortable and summable, not a string); ids with
leading zeros, long digit strings and anything else stay text. A cell starting with `=` is a formula. `check` reopens the file and, when LibreOffice
is installed, recalculates it to find #REF!, #DIV/0!, #NAME? ... before the user does."""
import csv
import datetime as dt
import io
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

FORMATS = {"currency": '"$"#,##0.00', "percent": "0.0%", "int": "#,##0", "number": "#,##0.00", "date": "yyyy-mm-dd", "datetime": "yyyy-mm-dd hh:mm", "text": "@"}
ERRORS = ("#REF!", "#DIV/0!", "#NAME?", "#VALUE!", "#N/A", "#NULL!", "#NUM!")
_NUM = re.compile(r"^[-+]?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$")
_PCT = re.compile(r"^[-+]?\d+(\.\d+)?\s?%$")
_CUR = re.compile(r"^([-+]?)([$€£])\s?([-+]?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DT = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?$")


@dataclass
class Sheet:
    name: str
    rows: List[list]
    formats: Dict[str, str] = field(default_factory=dict)
    totals: bool = False
    chart: Optional[dict] = None


def coerce(v: Any) -> Tuple[Any, str]:
    """(value, kind) where kind is '' for text/other, else one of currency, percent, int, number, date, datetime."""
    if not isinstance(v, str):
        if isinstance(v, bool) or v is None:
            return v, ""
        return v, ("int" if isinstance(v, int) else "number" if isinstance(v, float) else "")
    s = v.strip()
    if not s or s.startswith("="):
        return (s or None), ""
    if _CUR.match(s):
        m = _CUR.match(s)
        return float((m.group(1) + m.group(3)).replace(",", "")), "currency"          # type: ignore[union-attr]
    if _PCT.match(s):
        return float(s.rstrip("% ").strip()) / 100, "percent"
    if _NUM.match(s):
        digits = s.lstrip("+-")
        if (len(digits) > 1 and digits[0] == "0" and "." not in digits and "," not in digits) or len(digits.replace(",", "")) >= 16:
            return v, ""                                                   # 007, 0049123, card numbers: identifiers, not quantities
        n = float(s.replace(",", ""))
        return (int(n), "int") if "." not in s else (n, "number")
    try:
        if _DATE.match(s):
            return dt.datetime.strptime(s, "%Y-%m-%d"), "date"
        if _DT.match(s):
            return dt.datetime.fromisoformat(s.replace("T", " ")), "datetime"
    except ValueError:
        pass
    return v, ""


def _rows_of(data: Any) -> List[list]:
    if data and isinstance(data[0], dict):
        keys: List[str] = []
        for r in data:
            keys += [k for k in r if k not in keys]
        return [keys] + [[r.get(k, "") for k in keys] for r in data]
    return [list(r) for r in data]


def _csv_rows(text: str) -> List[list]:
    text = text.strip()
    if not text:
        return []
    try:
        dialect: Any = csv.Sniffer().sniff(text.splitlines()[0], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [row for row in csv.reader(io.StringIO(text), dialect)]


def parse(content: str) -> List[Sheet]:
    text = content.strip()
    if text[:1] in "[{":
        data = json.loads(text)
        if isinstance(data, list):
            return [Sheet("Sheet1", _rows_of(data))]
        items = data["sheets"] if isinstance(data.get("sheets"), list) else [{"name": k, **(v if isinstance(v, dict) else {"rows": v})} for k, v in data.items()]
        out = []
        for i, it in enumerate(items):
            rows = _rows_of(it.get("records") or it.get("rows") or [])
            out.append(Sheet(str(it.get("name") or f"Sheet{i + 1}"), rows, dict(it.get("formats") or {}), bool(it.get("totals")), it.get("chart")))
        return out
    parts = re.split(r"^##\s*Sheet:\s*(.+?)\s*$", text, flags=re.M | re.I)
    if len(parts) == 1:
        return [Sheet("Sheet1", _csv_rows(text))]
    sheets = [Sheet("Sheet1", _csv_rows(parts[0]))] if parts[0].strip() else []
    for name, body in zip(parts[1::2], parts[2::2], strict=False):
        sheets.append(Sheet(name, _csv_rows(body)))
    return sheets


def _title(name: str, used: List[str]) -> str:
    t = re.sub(r"[\\/*?:\[\]]", " ", name).strip()[:31] or "Sheet"
    base, n = t, 2
    while t.lower() in (u.lower() for u in used):
        t = f"{base[:28]} {n}"
        n += 1
    return t


def _column_format(kinds: List[str], values: List[Any]) -> str:
    seen = {k for k in kinds if k}
    if len(seen) == 1 and all(k for k in kinds):
        k = seen.pop()
        if k == "int":
            return "#,##0" if any(abs(v) >= 1000 for v in values if isinstance(v, (int, float))) else "General"
        return FORMATS[k]
    if seen <= {"int", "number"} and seen and all(k for k in kinds):
        return FORMATS["number"]
    return "General"


def build(sheets: List[Sheet], f: Path) -> str:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo
    if not sheets or not any(s.rows for s in sheets):
        raise ValueError("the spreadsheet has no rows: give CSV text, JSON rows, or {\"sheets\": [...]}")
    wb = Workbook()
    wb.remove(wb.active)
    head_fill, head_font = PatternFill("solid", fgColor="1F3864"), Font(bold=True, color="FFFFFF")
    thin = Side(style="thin", color="D0D5DD")
    used: List[str] = []
    summary = []
    for sh in sheets:
        ws = wb.create_sheet(_title(sh.name, used))
        used.append(ws.title)
        rows = sh.rows
        if not rows:
            continue
        width = max(len(r) for r in rows)
        header = [("" if c is None else str(c)) for c in rows[0]] + [""] * (width - len(rows[0]))
        for ci, h in enumerate(header, 1):
            c = ws.cell(row=1, column=ci, value=h)
            c.fill, c.font, c.alignment = head_fill, head_font, Alignment(horizontal="center", vertical="center", wrap_text=True)
        cols: List[Tuple[List[str], List[Any]]] = [([], []) for _ in range(width)]
        for ri, r in enumerate(rows[1:], 2):
            for ci in range(1, width + 1):
                raw = r[ci - 1] if ci <= len(r) else None
                v, kind = coerce(raw)
                if v is None and raw in (None, ""):
                    continue
                cell = ws.cell(row=ri, column=ci, value=v)
                if isinstance(v, str) and v.startswith("="):
                    kind = "number"                                           # a formula: show it like a number column unless a format says otherwise
                cols[ci - 1][0].append(kind)
                cols[ci - 1][1].append(v)
                cell.border = Border(bottom=thin)
        last = len(rows)
        fmts = {k.lower(): FORMATS.get(str(v).lower(), str(v)) for k, v in sh.formats.items()}
        for ci in range(1, width + 1):
            kinds, vals = cols[ci - 1]
            nf = fmts.get(header[ci - 1].lower()) or _column_format([k for k in kinds], vals)
            plain = [v for v in vals if not (isinstance(v, str) and v.startswith("="))]
            numeric = bool(vals) and all(k in ("int", "number", "currency", "percent") for k in kinds)
            dated = bool(vals) and all(k in ("date", "datetime") for k in kinds)
            for ri in range(2, last + 1):
                cell = ws.cell(row=ri, column=ci)
                if cell.value is None:
                    continue
                if nf != "General":
                    cell.number_format = nf
                if numeric:
                    cell.alignment = Alignment(horizontal="right")
                elif dated:
                    cell.alignment = Alignment(horizontal="center")
            shown = [len(f"{v:,.2f}" if isinstance(v, float) else str(v)) for v in plain] or [0]
            ws.column_dimensions[get_column_letter(ci)].width = min(max(len(header[ci - 1]) + 3, max(shown) + 2, 8), 60)
        if sh.totals and last > 1:
            ws.cell(row=last + 1, column=1, value="Total").font = Font(bold=True)
            for ci in range(1, width + 1):
                kinds, _ = cols[ci - 1]
                if kinds and all(k in ("int", "number", "currency") for k in kinds) and ci > 1:
                    L = get_column_letter(ci)
                    c = ws.cell(row=last + 1, column=ci, value=f"=SUM({L}2:{L}{last})")
                    c.font, c.number_format = Font(bold=True), (ws.cell(row=2, column=ci).number_format or "General")
                    c.border = Border(top=Side(style="medium", color="1F3864"))
        names_ok = all(header) and len({h.lower() for h in header}) == len(header)
        if names_ok and last > 1:
            t = Table(displayName=re.sub(r"\W", "_", "T_" + ws.title)[:30], ref=f"A1:{get_column_letter(width)}{last}")
            t.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=True)
            ws.add_table(t)
        else:
            ws.auto_filter.ref = f"A1:{get_column_letter(width)}{last}"
        ws.freeze_panes = "A2"
        ws.row_dimensions[1].height = 24
        ws.print_title_rows = "1:1"
        ws.page_setup.orientation = "landscape" if width > 6 else "portrait"
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        if sh.chart and last > 1:
            ch = sh.chart
            kind = str(ch.get("type", "bar")).lower()
            chart = {"line": LineChart, "pie": PieChart}.get(kind, BarChart)()
            if kind == "bar":
                chart.type = "bar"
            elif kind in ("column", "col"):
                chart.type = "col"
            chart.title = ch.get("title") or None

            def idx(x: Any) -> int:
                if isinstance(x, int):
                    return x
                return next((i + 1 for i, h in enumerate(header) if h.lower() == str(x).lower()), 0)  # noqa: B023 (called within this same iteration, never deferred)
            ys = [idx(y) for y in (ch.get("y") or [])] or [i for i in range(2, width + 1) if cols[i - 1][0] and all(k in ("int", "number", "currency") for k in cols[i - 1][0])][:3]
            xi = idx(ch.get("x", 1)) or 1
            for yi in [y for y in ys if y]:
                chart.add_data(Reference(ws, min_col=yi, min_row=1, max_row=last), titles_from_data=True)
            chart.set_categories(Reference(ws, min_col=xi, min_row=2, max_row=last))
            chart.width, chart.height = 18, 9
            ws.add_chart(chart, f"{get_column_letter(width + 2)}2")
        summary.append(f"{ws.title}: {last} rows")
    wb.save(str(f))
    n = sum(len(s.rows) for s in sheets)
    return f"spreadsheet with {n} rows in {len(wb.worksheets)} sheet(s) ({'; '.join(summary)})"


def check(f: Path, run=subprocess.run, have=shutil.which) -> List[str]:
    """Problems found by reopening the file (and recalculating it with LibreOffice when present). Empty list = nothing wrong found."""
    from openpyxl import load_workbook
    out: List[str] = []
    try:
        wb = load_workbook(str(f))
    except Exception as e:
        return [f"the file does not open again ({type(e).__name__}): regenerate it"]
    names = {w.title for w in wb.worksheets}
    formulas = 0
    for ws in wb.worksheets:
        if ws.max_row <= 1 and ws.max_column <= 1 and ws.cell(1, 1).value is None:
            out.append(f"sheet {ws.title!r} is empty")
        for row in ws.iter_rows():
            for c in row:
                if isinstance(c.value, str) and c.value.startswith("="):
                    formulas += 1
                    for ref in re.findall(r"'([^']+)'!|\b([A-Za-z_][\w.]*)!", c.value):
                        sheet = ref[0] or ref[1]
                        if sheet not in names:
                            out.append(f"{ws.title}!{c.coordinate} refers to a sheet that does not exist: {sheet!r}")
    exe = have("soffice") or have("libreoffice")
    if formulas and exe:
        with tempfile.TemporaryDirectory() as td:
            try:
                run([exe, f"-env:UserInstallation=file://{td}/profile", "--headless", "--convert-to", "xlsx", "--outdir", td + "/out", str(f)],
                    capture_output=True, timeout=90)
                calc = load_workbook(td + "/out/" + f.name, data_only=True)
            except Exception:
                calc = None
            if calc is not None:
                bad = [f"{ws.title}!{c.coordinate} = {c.value}" for ws in calc.worksheets for row in ws.iter_rows() for c in row
                       if isinstance(c.value, str) and c.value.strip() in ERRORS]
                if bad:
                    out.append("formulas that calculate to an error: " + ", ".join(bad[:6]) + (f" (+{len(bad) - 6} more)" if len(bad) > 6 else ""))
    return out
