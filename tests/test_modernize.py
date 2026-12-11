"""`atun modernize`: a preview first, safe fixes only with --apply, tests afterwards, nothing outside the project."""
import shutil

import pytest

from atun.cli.modernize import files_under, run_modernize
from atun.code.diagnostics import locate

OLD = "import os\nfrom typing import Optional\n\n\ndef where(p: Optional[str]) -> str:\n    return os.path.join('a', p or '')\n"


@pytest.fixture
def proj(tmp_path, monkeypatch):
    if not (locate(tmp_path, "ruff") or shutil.which("ruff")):
        pytest.skip("ruff not installed")
    (tmp_path / "old.py").write_text(OLD)
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "skip.py").write_text(OLD)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def capture():
    lines = []
    return lines, lines.append


def test_the_preview_shows_a_diff_and_changes_nothing(proj):
    lines, out = capture()
    assert run_modernize(".", apply=False, out=out) == 0
    text = "\n".join(lines)
    assert "Optional[str]" in text and "preview" in text
    assert (proj / "old.py").read_text() == OLD


def test_apply_writes_the_safe_fixes_and_runs_the_tests(proj):
    (proj / "Makefile").write_text("test:\n\t@echo ok\n")
    lines, out = capture()
    assert run_modernize(".", apply=True, out=out) == 0
    new = (proj / "old.py").read_text()
    assert "str | None" in new and "Optional" not in new
    assert "Running the tests" in "\n".join(lines) and "Tests pass" in "\n".join(lines)
    assert (proj / "node_modules" / "skip.py").read_text() == OLD       # dependencies are never touched


def test_failing_tests_after_apply_are_reported_with_the_way_back(proj):
    (proj / "Makefile").write_text("test:\n\t@exit 3\n")
    lines, out = capture()
    assert run_modernize(".", apply=True, out=out) == 1
    assert "Tests FAIL" in "\n".join(lines) and "git diff" in "\n".join(lines)


def test_a_path_outside_the_project_is_refused(proj):
    lines, out = capture()
    assert run_modernize("../..", apply=True, out=out) == 2
    assert "not inside this project" in lines[0]


def test_dependency_and_build_folders_are_skipped(proj):
    names = {p.name for p in files_under(proj, proj)}
    assert names == {"old.py"}
