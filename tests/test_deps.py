"""Missing dependencies get installed (with consent), failures carry enough detail to iterate on, and the /root jail bug is fixed."""
import pytest

from atun.cli import setup_deps
from atun.runtime import deps
from atun.runtime.session import Session
from atun.tools.common import tool_error
from atun.tools.registry import make_tools


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    deps.reset_tried()
    monkeypatch.delenv("ATUN_AUTO_INSTALL", raising=False)
    yield
    deps.reset_tried()


def fake_installs(monkeypatch):
    done = []
    monkeypatch.setattr(deps, "install_python", lambda pkg, say: done.append(pkg) or True)
    monkeypatch.setattr(deps, "have_module", lambda m: m in {pkg.split("-")[0] for pkg in done} or m in {"pip"})
    return done


# ------------------------------------------------------------------ parsing and consent
def test_module_from_error_and_pip_names():
    assert deps.module_from_error("Traceback...\nModuleNotFoundError: No module named 'docx'") == "docx"
    assert deps.module_from_error("ImportError: No module named 'PIL.Image'") == "PIL"
    assert deps.module_from_error("ValueError: nope") is None and deps.module_from_error("") is None
    assert deps.MODULE_TO_PKG["docx"] == "python-docx" and deps.MODULE_TO_PKG["PIL"] == "pillow"


def test_auto_mode_installs_a_well_known_library_without_asking(tmp_path, monkeypatch):
    done = fake_installs(monkeypatch)
    s = Session(root=tmp_path, mode="auto")
    s.confirm = lambda *a: pytest.fail("asked")
    assert deps.ensure_module(s, "reportlab") and done == ["reportlab"]
    assert deps.ensure_module(s, "docx") is False or "python-docx" in done                  # mapped to its pip name


def test_manual_mode_asks_and_an_unknown_name_asks_even_in_auto_mode(tmp_path, monkeypatch):
    done = fake_installs(monkeypatch)
    asked = []
    s = Session(root=tmp_path, mode="manual")
    s.confirm = lambda cmd, why: asked.append(cmd) or False
    assert not deps.ensure_module(s, "reportlab") and not done and "pip install reportlab" in asked[0]
    deps.reset_tried()
    a = Session(root=tmp_path, mode="auto")
    a.confirm = lambda cmd, why: asked.append(cmd) or True
    assert deps.ensure_module(a, "totally_made_up_lib") and len(asked) == 2 and done == ["totally_made_up_lib"]      # a made-up name is never silent


def test_never_in_plan_mode_or_when_disabled_and_a_failed_install_is_not_retried(tmp_path, monkeypatch):
    done = fake_installs(monkeypatch)
    plan = Session(root=tmp_path, mode="auto", plan_only=True)
    assert not deps.ensure_module(plan, "reportlab") and not done
    monkeypatch.setenv("ATUN_AUTO_INSTALL", "0")
    assert not deps.ensure_module(Session(root=tmp_path, mode="auto"), "reportlab") and not done
    monkeypatch.setenv("ATUN_AUTO_INSTALL", "1")
    calls = []
    monkeypatch.setattr(deps, "install_python", lambda pkg, say: calls.append(pkg) or False)
    s = Session(root=tmp_path, mode="manual")                                                # ATUN_AUTO_INSTALL=1: no question
    assert not deps.ensure_module(s, "reportlab") and not deps.ensure_module(s, "reportlab") and calls == ["reportlab"]


def test_system_packages_need_privilege_else_the_command_is_printed(monkeypatch):
    n = deps.need("pandoc")
    msgs = []
    monkeypatch.setattr(deps, "pkg_manager", lambda: "apt")
    monkeypatch.setattr(deps, "_privilege", lambda: None)
    assert not deps.install_system(n, msgs.append) and "apt-get install -y --no-install-recommends pandoc" in msgs[-1] and "root" in msgs[-1]
    ran = []
    monkeypatch.setattr(deps, "_privilege", lambda: [])
    monkeypatch.setattr(deps, "_run", lambda cmd, say, timeout=900, env=None: ran.append(cmd) or (True, ""))
    monkeypatch.setattr(deps.shutil, "which", lambda t: "/usr/bin/" + t)
    assert deps.install_system(n, msgs.append) and ran[-1][:4] == ["apt-get", "install", "-y", "--no-install-recommends"] and ["apt-get", "update", "-qq"] in ran
    monkeypatch.setattr(deps, "pkg_manager", lambda: None)
    assert not deps.install_system(n, msgs.append) and "no known package" in msgs[-1]


# ------------------------------------------------------------------ run_code: a missing library is installed and the script runs again
def test_run_code_installs_the_missing_library_and_reruns(tmp_path, monkeypatch):
    mods = tmp_path / "mods"
    mods.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(mods))
    seen = []

    def fake_ensure(sess, module, say=None):
        seen.append(module)
        (mods / f"{module}.py").write_text("VALUE = 42\n")
        return True
    monkeypatch.setattr(deps, "ensure_module", fake_ensure)
    s = Session(root=tmp_path, mode="auto")
    run = {t.name: t for t in make_tools(s)}["run_code"]
    out = run.invoke({"language": "python", "code": "import fakepkg_abc\nprint('got', fakepkg_abc.VALUE)"})
    assert seen == ["fakepkg_abc"] and "got 42" in out and "installed fakepkg_abc automatically" in out


def test_run_code_says_how_to_install_when_it_was_not_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(deps, "ensure_module", lambda *a, **k: False)
    s = Session(root=tmp_path, mode="auto")
    run = {t.name: t for t in make_tools(s)}["run_code"]
    out = run.invoke({"language": "python", "code": "import definitely_not_here_xyz"})
    assert "ModuleNotFoundError" in out and "not installed and was not installed automatically" in out and "pip install definitely_not_here_xyz" in out


# ------------------------------------------------------------------ atun setup
def test_setup_check_lists_whats_missing_and_installing_reports_each(monkeypatch, capsys):
    n_ok = deps.Need("a", "fine", True, lambda: True, "python")
    state = {"b": False}
    n_b = deps.Need("b", "needed", True, lambda: state["b"], "python", pip="b>=1")
    n_c = deps.Need("c", "optional", False, lambda: False, "system", pkgs={"apt": "c"})
    monkeypatch.setattr(deps, "needs", lambda: [n_ok, n_b, n_c])
    assert setup_deps.run_setup(check_only=True) == 1
    out = capsys.readouterr().out
    assert "✔ a" in out and "✘ b" in out and "c " not in out.replace("✔ a", "")                  # optional ones are hidden without --all
    monkeypatch.setattr(deps, "install", lambda n, say: state.update(b=True) or True)
    assert setup_deps.run_setup(yes=True) == 0 and "all installed" in capsys.readouterr().out
    state["b"] = False
    monkeypatch.setattr(deps, "install", lambda n, say: False)
    assert setup_deps.run_setup(yes=True) == 1 and "By hand" in capsys.readouterr().out
    monkeypatch.setattr(deps, "install", lambda n, say: True)
    assert setup_deps.run_setup(yes=False) == 1                                                  # not a terminal and no --yes: it does not guess


# ------------------------------------------------------------------ documents: iterate instead of dying
DOC = "---\ntitle: T\n---\n::: card title=\"Box\"\ntext\n:::\n\n::: chart type=bar\na, 1\nb, 2\n:::\n"


def test_a_crashing_design_engine_falls_back_to_the_content_without_layout_and_says_so(tmp_path, monkeypatch):
    from atun.tools import richdoc
    real = richdoc.write_rich
    calls = []

    def flaky(f, content, root, theme="", allow=None, template=""):
        calls.append(":::" in content)
        if ":::" in content:
            raise IndexError("list index out of range")
        return real(f, content, root, theme, allow, template)
    monkeypatch.setattr(richdoc, "write_rich", flaky)
    t = {x.name: x for x in make_tools(Session(root=tmp_path, mode="auto"))}
    out = t["doc_write"].invoke({"path": "a.docx", "content": DOC})
    assert calls == [True, False] and "WITHOUT cards" in out and "IndexError" in out and "overwrite=true" in out and (tmp_path / "a.docx").exists()


def test_when_nothing_works_the_error_says_what_to_change(tmp_path, monkeypatch):
    from atun.tools import richdoc
    monkeypatch.setattr(richdoc, "write_rich", lambda *a, **k: (_ for _ in ()).throw(IndexError("boom")))
    monkeypatch.setattr("atun.tools.documents.shutil.which", lambda t: None)
    t = {x.name: x for x in make_tools(Session(root=tmp_path, mode="auto"))}
    out = t["doc_write"].invoke({"path": "a.docx", "content": DOC})
    assert out.startswith("error: cannot design .docx") and "IndexError" in out and "run_code" in out and not (tmp_path / "a.docx").exists()


def test_pdf_without_chromium_or_pandoc_names_the_fix_and_asks_for_chromium(tmp_path, monkeypatch):
    from atun.tools import richdoc
    from atun.tools.documents import write_document
    monkeypatch.setattr(richdoc, "pdf_available", lambda: False)
    monkeypatch.setattr("atun.tools.documents.shutil.which", lambda t: None)
    asked = []
    with pytest.raises(ValueError, match="atun setup"):
        write_document(tmp_path / "a.pdf", "# Hi\n", tmp_path, ensure=lambda key: asked.append(key) or False)
    assert asked == ["chromium"]


def test_missing_pandoc_is_requested_for_the_types_that_need_it(tmp_path, monkeypatch):
    from atun.tools.documents import write_document
    asked = []
    monkeypatch.setattr("atun.tools.documents.shutil.which", lambda t: None)
    with pytest.raises(ValueError, match="pandoc"):
        write_document(tmp_path / "a.odt", "# Hi\n", tmp_path, ensure=lambda key: asked.append(key) or False)
    assert asked == ["pandoc"]


def test_flatten_directives_keeps_the_content():
    from atun.tools.richdoc import flatten_directives
    out = flatten_directives(DOC)
    assert out.startswith("---\ntitle: T\n---") and "**Box**" in out and "text" in out and ":::" not in out
    assert out.count("```") == 2 and "a, 1" in out


# ------------------------------------------------------------------ error messages the model can act on
def test_tool_error_names_the_place_and_what_to_do():
    try:
        [][1]
    except IndexError as e:
        msg = tool_error(e, "doc_write")
    assert msg.startswith("error: IndexError: list index out of range") and "run_code" in msg and "doc_write" in msg
    try:
        from atun.tools.charts import render_flow
        render_flow("", {"primary": "#000", "accent": "#000", "tint": "#fff", "dark": "#000"})
    except ValueError as e:
        assert "charts.py" in tool_error(e) and "flow" in tool_error(e).lower()
    try:
        import not_a_real_module_zz  # noqa: F401
    except ModuleNotFoundError as e:
        assert "atun setup" in tool_error(e)


def test_the_loop_turns_a_tool_crash_into_text_with_the_location(tmp_path):
    from langchain_core.tools import tool

    from atun.core.loop import AgentLoop
    from tests.fakes import ScriptedLLM, call, say

    @tool
    def boom() -> str:
        """always fails"""
        return [][3]
    loop = AgentLoop(llm=ScriptedLLM([call("boom"), say("done")]), tools=[boom], system="s", budget_tokens=100000)
    from langchain_core.messages import HumanMessage
    res = loop.run([HumanMessage(content="go")])
    tool_msgs = [m.content for m in res.messages if m.type == "tool"]
    assert tool_msgs and "IndexError" in tool_msgs[0] and "boom" in tool_msgs[0]


# ------------------------------------------------------------------ the /root jail bug
def test_root_is_protected_only_for_other_users_and_atuns_own_temp_is_never_protected(tmp_path, monkeypatch):
    from atun.security import jail
    monkeypatch.setenv("HOME", "/root")                                                         # running AS root: /root is atun's own home
    assert "/root" not in jail.sensitive_paths() and "~/.ssh" in jail.sensitive_paths()
    assert not jail.is_sensitive(jail.real("/root/.cache/atun/tmp/x/main.py")) and jail.is_sensitive(jail.real("/root/.ssh/id_rsa"))
    monkeypatch.setenv("HOME", str(tmp_path / "alice"))                                         # another user: /root stays off limits
    assert "/root" in jail.sensitive_paths() and jail.is_sensitive(jail.real("/root/anything"))
    s = Session(root=tmp_path, mode="auto")
    td = s.tmpdir
    monkeypatch.setattr(jail, "SENSITIVE", [str(td.parent)])                                    # even a temp folder INSIDE a protected one is atun's own
    assert not s._protected(td / "scripts" / "a" / "main.py") and s._protected(td.parent / "other.txt")
