"""Enforces the package layering and basic module hygiene. If one of these fails, the structure is decaying."""
import ast
import importlib
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parent.parent / "atun"

# lowest layer first: a module may import its own package or anything EARLIER in this list
LAYERS = ["gpu", "config", "code", "security", "runtime", "llm", "tools", "skill", "core", "evals", "ui", "server", "cli"]
RANK = {name: i for i, name in enumerate(LAYERS)}


def modules():
    for p in sorted(PKG.rglob("*.py")):
        rel = p.relative_to(PKG)
        if rel.parts[:2] == ("evals", "tasks"):          # eval task projects are data (intentionally broken code), not modules
            continue
        if rel.name in ("__init__.py", "__main__.py") and len(rel.parts) == 1:
            continue
        if rel.name == "__main__.py":
            continue
        layer = rel.parts[0] if len(rel.parts) > 1 else rel.stem
        yield p, layer, "atun." + ".".join(rel.with_suffix("").parts).removesuffix(".__init__")


def runtime_imports(tree):
    """atun.* imports that execute at runtime (skips `if TYPE_CHECKING:` blocks)."""
    out = []

    def visit(nodes):
        for n in nodes:
            if isinstance(n, ast.If) and "TYPE_CHECKING" in ast.unparse(n.test):
                continue
            if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module and n.module.split(".")[0] == "atun":
                out.append(n.module)
            elif isinstance(n, ast.Import):
                out.extend(a.name for a in n.names if a.name.split(".")[0] == "atun")
            for field in ("body", "orelse", "finalbody", "handlers"):
                visit(getattr(n, field, []) or [])
    visit(tree.body)
    return out


@pytest.mark.parametrize("path,layer,name", list(modules()), ids=lambda v: v.name if isinstance(v, Path) else None)
def test_layering(path, layer, name):
    assert layer in RANK, f"{name}: unknown layer '{layer}' - add it to LAYERS deliberately"
    bad = []
    for imp in runtime_imports(ast.parse(path.read_text())):
        parts = imp.split(".")
        target = parts[1] if len(parts) > 1 else None
        if target is None or target not in RANK:
            continue
        if RANK[target] > RANK[layer]:
            bad.append(imp)
    assert not bad, f"{name} (layer '{layer}') imports from a HIGHER layer: {bad}"


def test_no_module_import_cycles():
    graph = {}
    for path, _, name in modules():
        deps = set()
        for imp in runtime_imports(ast.parse(path.read_text())):
            parts = imp.split(".")
            while parts and ".".join(parts) not in {n for _, _, n in modules()}:
                parts.pop()
            if len(parts) > 1:
                deps.add(".".join(parts))
        graph[name] = deps
    state = {}

    def dfs(n, stack):
        state[n] = 1
        for d in graph.get(n, ()):
            if state.get(d) == 1:
                raise AssertionError("import cycle: " + " -> ".join(stack + [n, d]))
            if d not in state:
                dfs(d, stack + [n])
        state[n] = 2
    for n in graph:
        if n not in state:
            dfs(n, [])


@pytest.mark.parametrize("name", [n for _, _, n in modules()])
def test_every_module_imports_cleanly(name):
    importlib.import_module(name)


def test_no_bare_except():
    offenders = []
    for path, _, name in modules():
        for n in ast.walk(ast.parse(path.read_text())):
            if isinstance(n, ast.ExceptHandler) and n.type is None:
                offenders.append(f"{name}:{n.lineno}")
    assert not offenders, f"bare 'except:' hides errors: {offenders}"
