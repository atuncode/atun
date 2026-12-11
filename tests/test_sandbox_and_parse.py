from atun.core.script import extract_code, run_code


def test_extract_largest_block_and_strip_think():
    t = "<think>```x```</think>text\n```python\nprint(1)\n```\n```python\nprint(1)\nprint(2)\n```"
    assert extract_code(t) == "print(1)\nprint(2)\n"


def test_extract_unterminated_fence():
    assert extract_code("```perl\nprint 1;\n").strip() == "print 1;"


def test_python_ok_and_error():
    assert run_code("print('hi')")["stdout"].strip() == "hi"
    r = run_code("raise SystemExit(3)")
    assert not r["ok"] and r["exit_code"] == 3


def test_syntax_error_phase():
    r = run_code("def (:", "python")
    assert not r["ok"] and r["phase"] == "syntax"


def test_perl_ok_and_syntax_error():
    assert run_code("print qq(hola\\n);", "perl")["stdout"].strip() == "hola"
    r = run_code("print (;", "perl")
    assert not r["ok"] and r["phase"] == "syntax"


def test_timeout(monkeypatch):
    monkeypatch.setenv("ATUN_RUN_TIMEOUT", "1")
    r = run_code("import time; time.sleep(10)")
    assert r["timed_out"]
