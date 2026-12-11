
from atun.cli import doctor as d


def test_runtime_checks_pass_here():
    rows = d.check_runtime()
    assert any(r.name == "python" and r.ok and r.critical for r in rows)


def test_documents_report_missing_tools_with_hints():
    rows = d.check_documents(which=lambda t: None, find_spec=lambda m: None)
    assert all(not r.ok for r in rows)
    libs = next(r for r in rows if r.name == "python libs")
    assert "python-docx" in libs.detail and "pip install" in libs.hint


def test_documents_ok_when_everything_present():
    rows = d.check_documents(which=lambda t: "/usr/bin/" + t, find_spec=lambda m: object())
    assert all(r.ok for r in rows)


def test_languages_split_installed_and_missing():
    rows = d.check_languages(which=lambda t: "/bin/x" if t in ("gcc", "perl") else None)
    names = {r.name: r for r in rows}
    assert "c" in names["installed"].detail and "go" in names["missing"].detail
    assert not names["missing"].ok


def test_exit_code_only_fails_on_critical():
    ok = d.Check("g", "n", True)
    warn = d.Check("g", "n", False, critical=False)
    crit = d.Check("g", "n", False, critical=True)
    assert d.exit_code([ok, warn]) == 0
    assert d.exit_code([ok, warn, crit]) == 1


def test_render_groups_marks_and_hints():
    txt = d.render([d.Check("Model", "ollama server", False, "not reachable", critical=True, hint="ollama serve"),
                    d.Check("Cloud", "aws", True, "/usr/bin/aws"), d.Check("Cloud", "terraform", False, "not installed")],
                   color=False)
    assert "Model" in txt and "✘" in txt and "→ ollama serve" in txt and "·" in txt and "1 critical problem(s)" in txt


def test_policy_check_reports_locked_managed_file(tmp_path, monkeypatch):
    from atun.config import managed_dir
    managed_dir().mkdir(parents=True)
    (managed_dir() / "managed-settings.json").write_text("{bad json")
    rows = d.check_policy(tmp_path)
    assert any(r.name == "locked" and r.critical for r in rows)
    assert d.exit_code(rows) == 1


def test_run_checks_without_model_has_no_network(tmp_path):
    rows = d.run_checks(tmp_path, model=False)
    assert not any(r.group == "Model" for r in rows)
    assert {"Runtime", "Languages", "Documents & images", "Cloud", "Policy", "Storage"} <= {r.group for r in rows}


def test_cli_doctor_command_runs(tmp_path, capsys):
    from atun.cli.main import main
    code = main(["--dir", str(tmp_path), "doctor", "--no-model", "--plain"])
    out = capsys.readouterr().out
    assert code in (0, 1) and "Runtime" in out and "Policy" in out


def test_jail_rows_report_level_and_sandbox_availability(tmp_path, monkeypatch):
    import subprocess as sp
    monkeypatch.setenv("ATUN_JAIL", "paths")
    ok = d.check_jail(tmp_path, runner=lambda *a, **k: sp.CompletedProcess(a, 0), which=lambda t: "/usr/bin/bwrap")
    assert {r.name for r in ok} == {"level", "bubblewrap sandbox", "path scanning"} and all(r.ok for r in ok)
    blocked = d.check_jail(tmp_path, runner=lambda *a, **k: sp.CompletedProcess(a, 1), which=lambda t: "/usr/bin/bwrap")
    row = next(r for r in blocked if r.name == "bubblewrap sandbox")
    assert row.ok and "blocked" in row.detail and not row.critical             # not required -> only informational
    monkeypatch.setenv("ATUN_JAIL", "bwrap")
    row = next(r for r in d.check_jail(tmp_path, runner=lambda *a, **k: sp.CompletedProcess(a, 1),
                                       which=lambda t: "/usr/bin/bwrap") if r.name == "bubblewrap sandbox")
    assert not row.ok and row.critical                                          # demanded but unusable: critical


def test_run_checks_includes_the_jail_group(tmp_path):
    assert "Jail" in {r.group for r in d.run_checks(tmp_path, model=False)}


def test_tesseract_without_language_data_is_not_a_green_tick():
    rows = d.check_documents(which=lambda t: "/usr/bin/" + t, find_spec=lambda m: object(), langs=lambda: ["osd"])
    t = next(r for r in rows if r.name == "tesseract")
    assert not t.ok and "WITHOUT language data" in t.detail and "tesseract-ocr-eng" in t.hint
    ok = next(r for r in d.check_documents(which=lambda t: "/usr/bin/" + t, find_spec=lambda m: object(), langs=lambda: ["eng", "osd"]) if r.name == "tesseract")
    assert ok.ok


def test_vision_row_follows_the_model(monkeypatch):
    monkeypatch.setenv("ATUN_VISION", "0")
    assert "off" in d.check_vision()[0].detail
    monkeypatch.setenv("ATUN_VISION", "1")
    assert d.check_vision()[0].detail.startswith("on")
