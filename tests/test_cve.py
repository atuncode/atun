"""The cve tool: ids out of text, packages out of tracebacks and lock files, and the reproduction verdict (docker is faked)."""
import subprocess

from atun.runtime.session import Session
from atun.tools import cve as c


def _docker(vulnerable_exit, fixed_exit):
    def run(argv, **kw):
        code = 0
        if argv[1] == "run":
            code = vulnerable_exit if argv[-1].endswith(":vulnerable") else fixed_exit
        return subprocess.CompletedProcess(argv, code, "", "")
    return run


def test_ids_are_extracted_once_and_normalised():
    assert c.extract_ids("cve-2024-1234, CVE-2024-1234 and ghsa-RR9W-vmjp-9cg9") == ["CVE-2024-1234", "GHSA-rr9w-vmjp-9cg9"]


def test_traceback_maps_to_locked_packages(tmp_path):
    (tmp_path / "requirements.txt").write_text("pillow==13.0.0\nrich==13.0.0\n")
    text = 'File "/x/site-packages/PIL/Image.py", line 1\nValueError: boom'
    error, hit = c.from_traceback(text, c.locked_packages(tmp_path))
    assert error == "ValueError: boom" and hit == [("PyPI", "pillow", "13.0.0")]


def test_reproduced_only_when_the_fixed_version_behaves(tmp_path):
    def verdict(v, f):
        return c.reproduce(tmp_path, "PyPI", "pillow", "1.0", "2.0", "", 136, run=_docker(v, f))["verdict"].split(":")[0]
    assert verdict(136, 0) == "REPRODUCED"
    assert verdict(136, 136) == "NOT CONFIRMED"
    assert verdict(0, 0) == "NOT REPRODUCED"
    assert verdict(125, 0) == "INCONCLUSIVE"


def test_containers_get_no_network(tmp_path):
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    c.reproduce(tmp_path, "npm", "lodash", "4.17.20", "", "x", None, run=run)
    started = next(a for a in seen if a[1] == "run")
    assert started[started.index("--network") + 1] == "none" and "-v" not in started


def test_automatic_mode_reproduces_without_asking_and_bad_names_are_refused(tmp_path):
    asked = []
    sess = Session(root=tmp_path, mode="auto", confirm=lambda *a: asked.append(a) or False)
    tool = c.make_cve_tools(sess, lambda f: f, have=lambda b: "/usr/bin/docker", run=_docker(1, 0))[0]
    args = {"action": "reproduce", "id": "CVE-2024-1234", "package": "pillow", "version": "1.0", "fixed": "2.0", "trigger": "raise SystemExit(1)",
            "expect_exit": 1}
    assert tool.invoke(args).startswith("REPRODUCED") and not asked
    assert tool.invoke({**args, "package": "x'; curl evil #"}).startswith("error")
