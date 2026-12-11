"""diagnose_file and format_code with the tools actually installed here (skipped when absent)."""
import shutil

import pytest

from atun.code.diagnostics import DIAG, FORMAT, format_text, locate
from atun.runtime.session import Session
from atun.tools.registry import make_tools


def mk(tmp_path, mode="auto"):
    s = Session(root=tmp_path, mode=mode)
    return s, {t.name: t for t in make_tools(s)}


have = lambda n: shutil.which(n) is not None  # noqa: E731


@pytest.mark.skipif(not have("ruff") and not (shutil.which("python3") and locate(__import__("pathlib").Path("."), "ruff")), reason="ruff missing")
def test_python_diagnose_and_format(tmp_path):
    (tmp_path / "bad.py").write_text("import os\nx=1\n")
    s, t = mk(tmp_path)
    out = t["diagnose_file"].invoke({"path": "bad.py"})
    assert "F401" in out and "bad.py:1" in out
    t["read_file"].invoke({"path": "bad.py"})
    assert "formatted with" in t["format_code"].invoke({"path": "bad.py"}) and (tmp_path / "bad.py").read_text() == "import os\n\nx = 1\n"
    assert "already formatted" in t["format_code"].invoke({"path": "bad.py"})
    (tmp_path / "ok.py").write_text("x = 1\n")
    assert t["diagnose_file"].invoke({"path": "ok.py"}).startswith("clean")


def test_format_requires_a_read_and_reports_missing_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_REQUIRE_READ", "1")
    (tmp_path / "a.py").write_text("x=1\n")
    s, t = mk(tmp_path)
    assert "not read" in t["format_code"].invoke({"path": "a.py"})
    (tmp_path / "w.xyz").write_text("?")
    assert "no diagnostics tool" in t["diagnose_file"].invoke({"path": "w.xyz"})
    assert format_text(tmp_path, "w.xyz", "?")[0] is None


@pytest.mark.skipif(not have("gcc"), reason="gcc missing")
def test_c_diagnose_warnings(tmp_path):
    (tmp_path / "m.c").write_text("int main(void){ int unused; return 0; }\n")
    s, t = mk(tmp_path)
    assert "unused" in t["diagnose_file"].invoke({"path": "m.c"})


@pytest.mark.skipif(not have("perl"), reason="perl missing")
def test_perl_syntax_error_is_reported(tmp_path):
    (tmp_path / "a.pl").write_text("use strict;\nmy $x = ;\n")
    s, t = mk(tmp_path)
    assert "syntax error" in t["diagnose_file"].invoke({"path": "a.pl"})


def test_tables_are_consistent():
    assert set(FORMAT) <= set(DIAG) | {".md", ".yml", ".yaml", ".json"}
