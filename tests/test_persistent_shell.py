import os
import time

import pytest

from atun.runtime.shell import PersistentShell, supported

pytestmark = pytest.mark.skipif(not supported(), reason="needs bash on a POSIX system")


@pytest.fixture
def sh(tmp_path):
    s = PersistentShell(tmp_path)
    yield s
    s.close()


def test_cd_and_exports_persist_between_commands(sh, tmp_path):
    (tmp_path / "sub").mkdir()
    assert sh.run("cd sub").cwd == (tmp_path / "sub")
    r = sh.run("pwd; export GREETING=hello")
    assert r.output.strip() == str(tmp_path / "sub") and r.code == 0
    assert sh.run('echo "$GREETING from $(basename "$PWD")"').output.strip() == "hello from sub"


def test_functions_aliases_and_sourced_files_persist(sh, tmp_path):
    (tmp_path / "env.sh").write_text('export FROM_FILE=yes\nshout() { echo "${1^^}"; }\n')
    sh.run(". ./env.sh")
    assert sh.run("echo $FROM_FILE; shout abc").output.split() == ["yes", "ABC"]


def test_exit_code_and_stderr_are_reported(sh):
    r = sh.run("echo out; echo err >&2; exit_code=$(( 3 )); (exit $exit_code)")
    assert r.code == 3 and "out" in r.output and "err" in r.output


def test_multiline_unicode_and_quotes(sh):
    r = sh.run('x="it\'s"\nfor i in 1 2; do\n  echo "$x ñ $i"\ndone')
    assert r.output.splitlines() == ["it's ñ 1", "it's ñ 2"] and r.code == 0


def test_a_syntax_error_does_not_break_the_next_command(sh):
    r = sh.run("echo 'unterminated")
    assert r.code != 0 and not r.timed_out
    assert sh.run("echo still-works").output.strip() == "still-works"


def test_commands_cannot_swallow_the_protocol_through_stdin(sh):
    t = time.time()
    assert sh.run("cat").code == 0                                     # would hang forever if it read our stream
    assert sh.run("read -r line; echo got:[$line]").output.strip() == "got:[]"
    assert time.time() - t < 5


def test_output_that_looks_like_the_marker_is_harmless(sh):
    r = sh.run("echo '__ATUN_deadbeef__0:/etc'")
    assert "__ATUN_deadbeef__0:/etc" in r.output and r.code == 0


def test_timeout_kills_and_the_next_command_gets_a_fresh_shell_in_the_same_directory(sh, tmp_path):
    (tmp_path / "d").mkdir()
    sh.run("cd d; export KEEP=1")
    r = sh.run("sleep 30", timeout=1)
    assert r.timed_out and "TIMEOUT" in r.output
    nxt = sh.run("pwd; echo ${KEEP:-gone}")
    assert nxt.restarted and nxt.output.split() == [str(tmp_path / "d"), "gone"]


def test_exit_inside_the_command_is_survived(sh):
    r = sh.run("echo bye; exit 5")
    assert "bye" in r.output and "exited" in r.output and r.code == 5
    assert sh.run("echo back").output.strip() == "back"


def test_background_jobs_do_not_block_the_command(sh):
    t = time.time()
    r = sh.run("sleep 5 >/dev/null 2>&1 & echo started")
    assert r.output.strip() == "started" and time.time() - t < 3


def test_huge_output_is_capped_but_stays_in_sync(sh):
    r = sh.run("head -c 3000000 /dev/zero | tr '\\0' 'x'; echo")
    assert r.truncated and len(r.output) < 450_000 and "truncated" in r.output
    assert sh.run("echo ok").output.strip() == "ok"


def test_environment_is_isolated_per_session_and_tmpdir_is_honoured(tmp_path):
    a = PersistentShell(tmp_path, env={"TMPDIR": str(tmp_path / "t")})
    b = PersistentShell(tmp_path)
    try:
        a.run("export ONLY_IN_A=1")
        assert b.run("echo ${ONLY_IN_A:-unset}").output.strip() == "unset"
        assert a.run("echo $TMPDIR").output.strip() == str(tmp_path / "t")
    finally:
        a.close()
        b.close()


def test_close_is_idempotent_and_kills_children(tmp_path):
    s = PersistentShell(tmp_path)
    s.run("echo hi")
    pid = s.proc.pid
    s.close()
    s.close()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
