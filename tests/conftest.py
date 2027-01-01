import sys

import pytest

sys.dont_write_bytecode = True                                  # no __pycache__ folders inside the repo, ever


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Never read the developer's real settings/state during tests."""
    monkeypatch.setenv("ATUN_CONFIG_DIR", str(tmp_path / "_cfg"))
    monkeypatch.setenv("ATUN_MANAGED_DIR", str(tmp_path / "_managed"))
    monkeypatch.setenv("ATUN_STATE_DIR", str(tmp_path / "_state"))
    monkeypatch.setenv("ATUN_HOME", str(tmp_path / "_home"))               # ~/.atun: user skills and the trust record
    monkeypatch.setenv("ATUN_WORKSPACE", str(tmp_path / "_workspace"))      # scripts and builds never write into the repo
    monkeypatch.setenv("ATUN_BROWSER_LIVE", "0")             # a test never attaches to the developer's running Chrome
    monkeypatch.setenv("ATUN_OPEN_BROWSER", "0")              # a test never opens a browser, reads the clipboard or waits for a key
    monkeypatch.setenv("ATUN_WATCH_CLIPBOARD", "0")
    monkeypatch.setenv("ATUN_GPU", "none")                   # the tests must not depend on the GPU of the machine that runs them (NVIDIA changes the default model and window)
    from atun import gpu
    gpu.reset()
    monkeypatch.setenv("ATUN_REQUIRE_READ", "0")            # tests that edit directly; test_read_before_edit turns it on
    monkeypatch.setenv("ATUN_WARM", "false")        # no background LLM warm-up thread outliving a test's captured stdout
