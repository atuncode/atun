from pathlib import Path

import pytest

from atun.security import jail
from atun.security.jail import Scope, is_sensitive, outside_paths, path_tokens


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x")
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "key.txt").write_text("k")
    return root


def outs(cmd, proj, **kw):
    return [str(p) for p in outside_paths(cmd, proj, Scope(proj, **kw))]


def test_inside_paths_are_fine(proj):
    assert outs("cat src/a.py", proj) == []
    assert outs(f"cat {proj}/src/a.py", proj) == []
    assert outs("ls ./src && grep -rn foo .", proj) == []
    assert outs("echo hi > out.txt", proj) == []


def test_outside_paths_are_found_in_many_spellings(proj, tmp_path):
    other = str(tmp_path / "secret")
    assert outs(f"cat {other}/key.txt", proj) == [str(Path(other).resolve() / "key.txt")]
    assert outs("cat ../secret/key.txt", proj) == [str((tmp_path / "secret" / "key.txt").resolve())]
    assert outs(f"cp src/a.py {other}/copy.py", proj) == [str(Path(other).resolve() / "copy.py")]
    assert outs(f"echo x >{other}/new.txt", proj)                              # redirection glued to the path
    assert outs(f"tool --out={other}/r.txt", proj)                             # --flag=/path
    assert outs(f"cat {other}/*.txt", proj)                                    # globs: judged by their directory
    assert outs("cd ..", proj)                                                 # leaving the jail with cd
    assert outs("cd", proj) == [str(jail.real("~"))]                           # bare cd goes home


def test_variables_and_symlinks_cannot_smuggle_a_path_out(proj, tmp_path, monkeypatch):
    monkeypatch.setenv("SECRETS", str(tmp_path / "secret"))
    assert outs("cat $SECRETS/key.txt", proj)
    (proj / "link").symlink_to(tmp_path / "secret")                            # a link inside the project, pointing out
    assert outs("cat link/key.txt", proj) == [str((tmp_path / "secret" / "key.txt").resolve())]


def test_things_that_only_look_like_paths_are_ignored(proj):
    assert outs('curl -s localhost:8000/api/v1/users', proj) == []             # URL path, does not exist on disk
    assert outs('grep "/api/v1" src/a.py', proj) == []
    assert outs("git log --oneline -5", proj) == []
    assert outs("python -c 'print(1)'", proj) == []


def test_system_binaries_private_temp_and_devices_are_allowed(proj, tmp_path):
    private = tmp_path / "session-tmp"
    private.mkdir()
    assert outs("/usr/bin/env python3 -V", proj) == []
    assert outs("make > /dev/null 2>&1", proj) == []
    assert outs(f"gcc -o {private}/prog a.c && {private}/prog", proj, temp=private) == []     # the session's own temp dir
    if Path("/usr/include/stdio.h").exists():                      # only binaries/libraries are free, other system files ask
        assert outs("cat /usr/include/stdio.h", proj) == [str(Path("/usr/include/stdio.h").resolve())]


def test_the_shared_tmp_is_NOT_free_to_use(proj):
    assert outs("cat /tmp/", proj) == ["/tmp"]
    assert outs("cp secrets.txt /tmp/leak.txt", proj) == [str(Path("/tmp/leak.txt").resolve())]    # parent exists: counts


def test_grants_and_policy_directories_open_exactly_that_directory(proj, tmp_path):
    other = tmp_path / "secret"
    assert outs(f"cat {other}/key.txt", proj)
    assert outs(f"cat {other}/key.txt", proj, grants={str(other.resolve()): {"read"}}) == []
    assert outs(f"cat {other}/key.txt", proj, extra=[str(other)]) == []
    assert outs("cat /etc/hostname", proj, grants={str(other.resolve()): {"read"}})             # a different directory


def test_write_needs_a_write_grant(proj, tmp_path):
    other = (tmp_path / "secret").resolve()
    s = Scope(proj, grants={str(other): {"read"}})
    assert s.allows(other / "key.txt", "read") and not s.allows(other / "key.txt", "write")
    assert Scope(proj, grants={str(other): {"read", "write"}}).allows(other / "key.txt", "write")
    assert not Scope(proj).allows(Path("/usr/bin/env"), "write") and Scope(proj).allows(Path("/usr/bin/env"), "read")


def test_sensitive_locations(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    assert is_sensitive(home / ".ssh" / "id_rsa") and is_sensitive(home / ".aws" / "credentials")
    assert is_sensitive(Path("/etc/shadow")) and not is_sensitive(home / "code" / "app.py")


def test_grant_dir_for(proj):
    assert jail.grant_dir_for(proj / "src") == proj / "src"
    assert jail.grant_dir_for(proj / "src" / "a.py") == proj / "src"
    assert jail.grant_dir_for(proj / "src" / "not-yet.py") == proj / "src"


def test_path_tokens_handles_unbalanced_quotes(proj):
    assert isinstance(path_tokens("echo 'unterminated /etc", proj), list)


def test_relative_names_that_exist_inside_the_project_stay_inside(proj):
    assert outs("cat src/a.py", proj) == [] and outs("wc -l src/a.py src/a.py", proj) == []
    assert outs("echo src/not-created-yet.txt", proj) == []                  # a non-existing relative name is not a path
