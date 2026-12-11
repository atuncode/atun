"""Spreadsheets: typed cells, sheets, formats, totals, charts, and the after-write check."""
import datetime as dt
import shutil

import pytest
from openpyxl import load_workbook

from atun.tools.sheet import Sheet, build, check, coerce, parse


def test_coerce_makes_real_values_and_keeps_identifiers_as_text():
    assert coerce("12.5") == (12.5, "number")
    assert coerce("1,200") == (1200, "int")
    assert coerce("$1,200.50") == (1200.5, "currency")
    assert coerce("-$5") == (-5.0, "currency")
    assert coerce("30%") == (0.3, "percent")
    assert coerce("2026-03-01") == (dt.datetime(2026, 3, 1), "date")
    assert coerce("007") == ("007", "")                   # id with leading zeros
    assert coerce("4111111111111111") == ("4111111111111111", "")      # card-like: never a float
    assert coerce("=SUM(A1:A3)") == ("=SUM(A1:A3)", "")
    assert coerce("hello") == ("hello", "")
    assert coerce("2026-13-45") == ("2026-13-45", "")     # not a date


def test_parse_csv_json_and_multi_sheet():
    assert parse("a,b\n1,2\n")[0].rows == [["a", "b"], ["1", "2"]]
    assert parse('[{"k": "a", "v": 1}]')[0].rows == [["k", "v"], ["a", 1]]
    s = parse("## Sheet: Sales\nm,v\nJan,1\n## Sheet: Costs\nm,v\nJan,2\n")
    assert [x.name for x in s] == ["Sales", "Costs"]
    j = parse('{"sheets": [{"name": "X", "records": [{"a": 1}], "totals": true}]}')
    assert j[0].name == "X" and j[0].totals


def test_build_types_formats_table_and_totals(tmp_path):
    f = tmp_path / "t.xlsx"
    build(parse("item,price,share,day\napple,$1200.50,30%,2026-03-01\npear,$300,70%,2026-03-02\n"), f)
    ws = load_workbook(f).active
    assert ws["B2"].value == 1200.5 and "$" in ws["B2"].number_format
    assert ws["C2"].value == 0.3 and ws["C2"].number_format == "0.0%"
    assert isinstance(ws["D2"].value, dt.datetime) and ws["D2"].number_format == "yyyy-mm-dd"
    assert ws.freeze_panes == "A2" and ws["A1"].font.bold and ws.tables


def test_totals_chart_and_sheet_names(tmp_path):
    f = tmp_path / "c.xlsx"
    sheets = [Sheet("Sales/Q1", [["m", "rev"], ["Jan", 10], ["Feb", 20.5]], totals=True, chart={"type": "bar", "x": "m", "y": ["rev"]}),
              Sheet("Sales/Q1", [["a"], [1]])]
    build(sheets, f)
    wb = load_workbook(f)
    assert [w.title for w in wb.worksheets] == ["Sales Q1", "Sales Q1 2"]
    assert wb["Sales Q1"]["B4"].value == "=SUM(B2:B3)" and wb["Sales Q1"]._charts


def test_empty_input_is_an_error(tmp_path):
    with pytest.raises(ValueError):
        build(parse(""), tmp_path / "e.xlsx")


def test_check_finds_missing_sheet_reference(tmp_path):
    f = tmp_path / "r.xlsx"
    build([Sheet("A", [["x", "y"], [1, "=Nope!A1"]])], f)
    assert any("does not exist" in p for p in check(f, have=lambda n: None))


@pytest.mark.skipif(not shutil.which("soffice"), reason="LibreOffice not installed")
def test_check_finds_calculation_errors_with_libreoffice(tmp_path):
    f = tmp_path / "d.xlsx"
    build([Sheet("A", [["x", "y", "ratio"], [1, 0, "=A2/B2"], [4, 2, "=A3/B3"]])], f)
    probs = check(f)
    assert any("#DIV/0!" in p for p in probs)
    g = tmp_path / "ok.xlsx"
    build([Sheet("A", [["x", "y", "sum"], [1, 2, "=A2+B2"]])], g)
    assert check(g) == []


def test_doc_read_shows_formulas_without_cached_values(tmp_path):
    from atun.tools.documents import read_document
    f = tmp_path / "f.xlsx"
    build([Sheet("A", [["x", "y"], [1, "=A2*2"]])], f)
    assert "=A2*2" in read_document(f)
