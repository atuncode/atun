
import pytest

from atun.code.repomap import file_summary, repo_map
from atun.runtime.session import Session
from atun.tools.registry import make_tools


@pytest.fixture
def big(tmp_path):
    """A 40-file project that must NOT be dumped in full."""
    r = tmp_path / "shop"
    (r / "app" / "core").mkdir(parents=True)
    (r / "app" / "web").mkdir()
    (r / "tests").mkdir()
    (r / ".github" / "workflows").mkdir(parents=True)
    (r / ".github" / "workflows" / "ci.yml").write_text("name: ci\n")
    (r / ".env").write_text("SECRET=1\n")
    (r / "README.md").write_text("# Shop\n\nA tiny web shop with a cart and checkout.\n")
    (r / "pyproject.toml").write_text("[project]\nname='shop'\n")
    (r / "app" / "__init__.py").write_text('"""The shop application package."""\n')
    (r / "app" / "main.py").write_text('"""Entry point: starts the web server."""\n\ndef run():\n    pass\n')
    for i in range(14):
        (r / "app" / "core" / f"m{i}.py").write_text(f'"""Core module {i}."""\n\ndef f{i}():\n    return {i}\n')
    for i in range(10):
        (r / "app" / "web" / f"v{i}.py").write_text(f'"""View {i}."""\n\nclass V{i}:\n    pass\n')
    for i in range(12):
        (r / "tests" / f"test_{i}.py").write_text(f"def test_{i}():\n    assert True\n")
    return r


def test_root_map_is_a_small_hierarchy_not_a_dump(big):
    m = repo_map(big, 2500)
    assert len(m) < 1200
    assert "shop: 40 files" in m or "40 files" in m.splitlines()[0]
    assert "A tiny web shop with a cart and checkout." in m                 # what the project is, from the README
    assert "entry points: app/main.py" in m
    assert "app/  " in m and "tests/  12 files" in m                        # every top-level directory, with counts
    assert "def f0" not in m and "class V0" not in m                        # no per-file symbols for subdirectories
    assert 'repo_map(path="app")' in m                                      # the next step is spelled out


def test_hidden_directories_and_dotfiles_are_not_in_the_map(big):
    m = repo_map(big, 2500) + repo_map(big, 2500, "app")
    assert ".github" not in m and ".env" not in m and "SECRET" not in m


def test_zooming_in_describes_every_file_in_one_line(big):
    m = repo_map(big, 2500, "app/core")
    assert m.splitlines()[0].startswith("app/core: 14 files")
    assert "app/core/m0.py (4l) - Core module 0." in m and "def f0:3" in m
    inner = repo_map(big, 2500, "app")
    assert "app/main.py (4l) - Entry point: starts the web server." in inner.replace("main.py (", "app/main.py (") or "main.py (4l) - Entry point" in inner
    assert "core/  14 files" in inner and "web/  10 files" in inner          # subdirectories are one-liners


def test_a_single_file_path_gives_its_summary_and_symbols(big):
    m = repo_map(big, 2500, "app/main.py")
    assert "Entry point: starts the web server." in m and "def run:3" in m


def test_output_is_deterministic_and_respects_the_budget(big):
    assert repo_map(big, 2500) == repo_map(big, 2500)                       # stable text keeps the model's cache valid
    for i in range(80):
        (big / "app" / "core" / f"extra_module_with_a_long_name_{i}.py").write_text('"""x"""\n' + "def f():\n    pass\n" * 3)
    m = repo_map(big, 700, "app/core")
    assert len(m) <= 700 + 60 and ("more" in m or "..." in m)


def test_small_projects_are_described_in_full_with_symbols(tmp_path):
    (tmp_path / "m.py").write_text("def add(a, b):\n    return a - b\n\nclass K:\n    def go(self):\n        return add(1, 2)\n")
    (tmp_path / "t.c").write_text("#include <stdio.h>\nint helper(int x) {\n    return x;\n}\n")
    m = repo_map(tmp_path, 2500)
    assert "m.py" in m and "def add:1" in m and "class K:4" in m and "K.go" in m and "helper" in m


def test_empty_and_missing(tmp_path):
    assert repo_map(tmp_path, 2500) == "(no source files found)"
    assert "no such path" in repo_map(tmp_path, 2500, "nope")


def test_read_deny_rules_hide_files_from_the_map(big):
    m = repo_map(big, 2500, "app", deny=lambda rel: rel.startswith("app/web"))
    assert "web/" not in m


@pytest.mark.parametrize("name,text,expected", [
    ("a.py", '"""Parses config files.\n\nLonger text."""\nimport os\n', "Parses config files."),
    ("a.py", "import os\n", ""),
    ("a.py", "def broken(:\n", ""),                                            # syntax errors never crash the map
    ("README.md", "\n# My Tool\n\ntext\n", "My Tool"),
    ("a.c", "/* Fast hash table.\n * more */\nint x;\n", "Fast hash table."),
    ("a.go", "// Package store keeps users.\npackage store\n", "Package store keeps users."),
    ("a.sh", "#!/bin/bash\n# Deploys the stack.\nset -e\n", "Deploys the stack."),
    ("a.js", "// Copyright 2020 Acme\n// License: MIT\n// Client for the API\n", "Client for the API"),
    ("a.pl", "# SPDX-License-Identifier: MIT\n# Counts words.\n", "Counts words."),
    ("config.toml", "[x]\n", ""),
])
def test_file_summary(tmp_path, name, text, expected):
    f = tmp_path / name
    f.write_text(text)
    assert file_summary(f) == expected


def test_list_dir_depth_and_skips(big):
    t = {x.name: x for x in make_tools(Session(root=big, mode="auto"))}
    flat = t["list_dir"].invoke({"path": "."})
    assert "app/" in flat and "README.md" in flat and "core" not in flat
    tree = t["list_dir"].invoke({"path": ".", "depth": 2})
    assert "  core/" in tree and "  web/" in tree and "  main.py" in tree
    assert "workflows" not in tree                                           # hidden directories are not descended into


def test_deny_rules_see_project_relative_paths_even_when_zooming_in(big):
    """Regression: zooming into a subdirectory used to pass 'web/v0.py' to the rule instead of 'app/web/v0.py'."""
    seen = []
    repo_map(big, 2500, "app/web", deny=lambda rel: seen.append(rel) or False)
    assert seen and all(r.startswith("app/web/") for r in seen)
    sess = Session(root=big, mode="auto")
    import json

    from atun.config import config_dir
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "settings.json").write_text(json.dumps({"permissions": {"deny": ["Read(app/web/**)"]}}))
    sess2 = Session(root=big, mode="auto")
    t = {x.name: x for x in make_tools(sess2)}
    zoomed = t["repo_map"].invoke({"path": "app/web"})
    assert "v0.py" not in zoomed and "View 0" not in zoomed                # the rule holds when asked about the directory itself
    assert "v0.py" in {x.name: x for x in make_tools(sess)}["repo_map"].invoke({"path": "app/web"})   # and only because of the rule
