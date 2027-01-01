"""Document turns: run_code called with command=, repeated wrong arguments, files named without their folder, brand colours."""
from atun.core.loops import LoopDetector
from atun.core.toolcalls import rename_aliases
from atun.core.verify import document_problems
from atun.tools import docstyle, richdoc


def test_command_is_accepted_as_code_for_run_code_only():
    assert rename_aliases("run_code", {"command": "ls"}) == {"code": "ls", "language": "bash"}
    assert rename_aliases("run_code", {"command": "x", "language": "python"}) == {"code": "x", "language": "python"}
    assert rename_aliases("run_code", {"code": "a", "command": "b"}) == {"code": "a", "command": "b"}
    assert rename_aliases("run_shell", {"command": "ls"}) == {"command": "ls"}


def test_the_same_wrong_call_is_noticed_even_when_retries_succeed():
    d, seen = LoopDetector(), []
    for i in range(6):
        seen.append(d.observe("doc_write", {"filename": i}, "error: wrong arguments for doc_write: path: missing (required). Call it again"))
        assert d.observe("doc_write", {"path": i}, f"created {i}") is None
    assert seen == [None, None, "nudge", None, None, "nudge"] and "doc_write" in d.message


def test_a_file_named_without_its_folder_is_found(tmp_path):
    (tmp_path / "reports" / "img").mkdir(parents=True)
    (tmp_path / "reports" / "img" / "sales.png").write_bytes(b"x")

    class Sess:
        root = tmp_path

        def stale_documents(self):
            return []
    assert document_problems(Sess(), "I saved sales.png") == []
    assert "gone.png" in document_problems(Sess(), "I saved gone.png")[0]
    assert "other/sales.png" in document_problems(Sess(), "I saved other/sales.png")[0]      # a wrong path is still wrong


def test_brand_colours_and_logo_without_a_box(tmp_path):
    (tmp_path / "l.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>')
    head = '---\ntitle: T\ncover: split\ncolor: "#1007A0"\naccent: "#FFB81C"\nlogo: l.svg\n'
    html = richdoc.to_html(head + "logo_box: false\n---\nhi", tmp_path, tmp_path)
    assert "#1007A0" in html and "#FFB81C" in html and 'style="background:none;padding:0"' in html
    assert 'style="background:none' not in richdoc.to_html(head + "---\nhi", tmp_path, tmp_path)
    assert docstyle.problems({"color": "blue"}) and not docstyle.problems({"color": "#1007A0"})
