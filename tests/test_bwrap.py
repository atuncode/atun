"""The kernel-enforced jail. Skipped where bubblewrap or unprivileged user namespaces are unavailable.

Two layers are tested separately: the sandbox itself (a PersistentShell inside bwrap, no path checks in front of it) and
the combination with the session's path gate."""
import subprocess
import tempfile
from pathlib import Path

import pytest

from atun.runtime.session import Session
from atun.runtime.shell import PersistentShell
from atun.security.jail import Scope, bwrap_available, bwrap_prefix, wrap_command
from atun.tools.registry import make_tools


def usable() -> bool:
    if not bwrap_available():
        return False
    try:
        return subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


pytestmark = pytest.mark.skipif(not usable(), reason="bubblewrap with user namespaces is not usable here")


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("PRIVATE")
    (home / "secret.txt").write_text("TOPSECRET-MARKER")
    proj = home / "proj"
    proj.mkdir()
    (proj / "a.txt").write_text("inside")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ATUN_JAIL", "bwrap")
    return type("W", (), {"home": home, "proj": proj, "tmp": tmp_path})


@pytest.fixture
def box(world):
    """A shell running inside the sandbox, with nothing but the kernel between the command and the system."""
    made = []

    def make(scope=None, network=True):
        sc = scope or Scope(world.proj)
        sh = PersistentShell(world.proj, argv_prefix=bwrap_prefix(world.proj, sc, network=network, cwd=world.proj))
        made.append(sh)
        return sh
    yield make
    for sh in made:
        sh.close()


# ------------------------------------------------------------------ the sandbox itself
def test_project_is_writable_and_readable(world, box):
    r = box().run("echo new > made.txt && cat a.txt made.txt")
    assert r.code == 0 and "inside" in r.output and "new" in r.output and (world.proj / "made.txt").read_text() == "new\n"


def test_the_rest_of_home_is_invisible_not_just_unwritable(world, box):
    sh = box()
    listing = sh.run(f"ls -A {world.home}").output.split()
    assert listing == ["proj"]                                               # the names are not even listed
    r = sh.run(f"cat {world.home}/secret.txt; cat {world.home}/.ssh/id_rsa")
    assert "PRIVATE" not in r.output and "TOPSECRET-MARKER" not in r.output and r.output.count("No such file") == 2


def test_the_system_is_read_only(box):
    r = box().run("touch /etc/atun-jail-probe 2>&1; touch /usr/atun-probe 2>&1; echo done")
    assert "done" in r.output and not Path("/etc/atun-jail-probe").exists() and not Path("/usr/atun-probe").exists()
    assert "Read-only" in r.output or "denied" in r.output.lower()


def test_tmp_is_private_per_session(box):
    box().run("echo leak > /tmp/atun-bwrap-probe")
    assert not Path("/tmp/atun-bwrap-probe").exists()


def test_exports_and_cd_persist_inside_the_sandbox(box):
    sh = box()
    sh.run("export WHO=jailed; mkdir -p sub && cd sub")
    assert "jailed in sub" in sh.run('echo "$WHO in $(basename "$PWD")"').output


def test_a_granted_directory_is_mounted_read_only_or_read_write_as_granted(world, box, request):
    made = tempfile.TemporaryDirectory(dir="/tmp")           # under /tmp whatever TMPDIR says (atun's own shell points it into $HOME)
    request.addfinalizer(made.cleanup)
    other = Path(made.name) / "shared"
    other.mkdir()
    (other / "data.txt").write_text("shared data")
    assert "shared data" not in box().run(f"cat {other}/data.txt").output                     # not granted: not there
    ro = box(Scope(world.proj, grants={str(other.resolve()): {"read"}}))
    assert "shared data" in ro.run(f"cat {other}/data.txt").output
    assert "Read-only" in ro.run(f"touch {other}/new.txt 2>&1").output and not (other / "new.txt").exists()
    rw = box(Scope(world.proj, grants={str(other.resolve()): {"read", "write"}}))
    rw.run(f"touch {other}/new.txt")
    assert (other / "new.txt").exists()


def test_network_can_be_cut(box):
    probe = "python3 -c \"import socket; s=socket.socket(); s.settimeout(2); s.connect(('1.1.1.1', 80))\" 2>/dev/null; echo rc=$?"
    assert "rc=0" not in box(network=False).run(probe).output


def test_prefix_is_built_from_the_scope(world):
    grant = str((world.home / "g").resolve())
    p = bwrap_prefix(world.proj, Scope(world.proj, grants={grant: {"write"}}), network=False, cwd=world.proj)
    binds = [tuple(p[i + 1:i + 3]) for i, a in enumerate(p) if a == "--bind"]
    assert "--unshare-net" in p and (str(world.proj.resolve()),) * 2 in binds and (grant, grant) in binds
    assert wrap_command(["bwrap"], "echo 'a b'").startswith("bwrap bash -c ")


# ------------------------------------------------------------------ sandbox + the session's path gate
def test_path_gate_still_asks_first_and_an_approval_mounts_the_directory(world):
    other = world.tmp / "shared"
    other.mkdir()
    (other / "data.txt").write_text("shared data")
    asked = []
    s = Session(root=world.proj, mode="auto")
    s.confirm_path = lambda paths, why, targets: asked.append(targets) or "once"          # 'once' must become 'session' here
    t = {x.name: x for x in make_tools(s)}
    try:
        out = t["run_shell"].invoke({"command": f"cat {other}/data.txt"})
        assert "shared data" in out and len(asked) == 1                                  # approved => actually reachable
        assert str(other.resolve()) in s.grants
        assert "shared data" in t["run_shell"].invoke({"command": f"cat {other}/data.txt"}) and len(asked) == 1
    finally:
        s.shutdown()


def test_a_command_that_slips_past_the_scanner_is_still_stopped_by_the_kernel(world):
    s = Session(root=world.proj, mode="auto")
    t = {x.name: x for x in make_tools(s)}
    try:
        out = t["run_shell"].invoke({"command": f"cat \"$(dirname {world.home}/secret.txt)/sec\"\"ret.txt\""})   # path built at run time
        assert "TOPSECRET-MARKER" not in out
    finally:
        s.shutdown()


def test_policy_can_demand_the_sandbox_even_when_the_user_switches_the_jail_off(world, monkeypatch):
    monkeypatch.setenv("ATUN_JAIL", "off")
    from atun.config import config_dir
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "settings.json").write_text('{"permissions": {"jail": "bwrap"}}')
    s = Session(root=world.proj, mode="auto")
    try:
        assert s.jail_mode == "bwrap"
        assert "TOPSECRET-MARKER" not in {x.name: x for x in make_tools(s)}["run_shell"].invoke(
            {"command": f"cat {world.home}/secret.txt"})
    finally:
        s.shutdown()
