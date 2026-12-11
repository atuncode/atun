
import pytest

from atun.code.instructions import load_instructions
from atun.config import config_dir, managed_dir
from atun.runtime.session import Session
from atun.tools.registry import make_tools


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "proj"
    (r / "sub" / "deep").mkdir(parents=True)
    return r


def test_default_mode_prefers_claude_md_over_agents_md(root):
    (root / "AGENTS.md").write_text("agents rules")
    assert "agents rules" in load_instructions(root)                       # no CLAUDE.md -> AGENTS.md is used
    (root / "CLAUDE.md").write_text("claude rules")
    out = load_instructions(root)
    assert "claude rules" in out and "agents rules" not in out


def test_modes(root):
    (root / "ATUN.md").write_text("atun rules")
    (root / "AGENTS.md").write_text("agents rules")
    both = load_instructions(root, "claude-md-and-agents-md")
    assert "atun rules" in both and "agents rules" in both
    only = load_instructions(root, "claude-md")
    assert "atun rules" in only and "agents rules" not in only


def test_managed_only_drops_project_and_user_files(root):
    managed_dir().mkdir(parents=True)
    (managed_dir() / "ATUN.md").write_text("org policy")
    config_dir().mkdir(parents=True)
    (config_dir() / "ATUN.md").write_text("my prefs")
    (root / "ATUN.md").write_text("project rules")
    out = load_instructions(root, "managed-only")
    assert "org policy" in out and "my prefs" not in out and "project rules" not in out
    full = load_instructions(root)
    assert full.index("org policy") < full.index("my prefs") < full.index("project rules")    # authority order


def test_nested_instructions_attach_once_when_reading_below(root):
    (root / "ATUN.md").write_text("root rules")
    (root / "sub" / "ATUN.md").write_text("sub rules")
    (root / "sub" / "deep" / "AGENTS.md").write_text("deep rules")
    (root / "sub" / "deep" / "x.py").write_text("x = 1\n")
    s = Session(root=root)
    load_instructions(root, s.policy.instruction_files, s.attached)         # what the system prompt already showed
    t = {x.name: x for x in make_tools(s)}
    first = t["read_file"].invoke({"path": "sub/deep/x.py"})
    assert "sub rules" in first and "deep rules" in first and "root rules" not in first
    second = t["read_file"].invoke({"path": "sub/deep/x.py"})
    assert "sub rules" not in second                                        # shown once per session


def test_long_files_are_capped(root):
    (root / "ATUN.md").write_text("x" * 50000)
    assert len(load_instructions(root)) < 7000
