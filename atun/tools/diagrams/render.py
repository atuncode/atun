"""Rendering glue shared by the tools: spec -> SVG/PNG/PDF with the layout engine, the dependency diagram built from the code index,
and regenerating every diagram of a project from its saved specs."""
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

from atun.tools.diagrams.glyphs import HINTS
from atun.tools.diagrams.icons import GROUP_ICON_FILES, find, index
from atun.tools.diagrams.layout import render_svg, review


def convert_svg(svg: str, out: Path, fmt: str) -> None:
    """SVG text -> png/pdf with whatever converter exists (rsvg-convert, Inkscape, ImageMagick, LibreOffice)."""
    try:                                                           # pure Python, a core dependency: works on a server with no converter installed
        import cairosvg
        if fmt == "png":
            cairosvg.svg2png(bytestring=svg.encode("utf-8"), write_to=str(out), scale=1.6, background_color="white")
        else:
            cairosvg.svg2pdf(bytestring=svg.encode("utf-8"), write_to=str(out))
        if out.exists() and out.stat().st_size > 0:
            return
    except Exception:                                              # no libcairo here, or an SVG it cannot draw: try the programs, then Chromium
        pass
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "d.svg"
        src.write_text(svg)
        tools = [("rsvg-convert", ["rsvg-convert", "-f", fmt, "-z", "1.6" if fmt == "png" else "1", "-o", str(out), str(src)]),
                 ("inkscape", ["inkscape", str(src), "-o", str(out), "--export-background=white"] + (["-d", "150"] if fmt == "png" else [])),
                 ("magick", ["magick", "-density", "150", "-background", "white", str(src), str(out)]),
                 ("convert", ["convert", "-density", "150", "-background", "white", str(src), str(out)])]
        for name, cmd in tools:
            if shutil.which(name):
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
                    return
        if fmt == "png":                                           # last resort: headless Chromium draws it (installed by `atun setup`)
            from atun.tools.charts import svg_to_png
            png = svg_to_png(svg, 1800)
            if png:
                out.write_bytes(png)
                return
        raise ValueError(f"could not make a .{fmt} from the SVG: run `atun setup` (installs what is needed), or use a .svg file name")


def pick_hint(name: str) -> bool:
    """Is `name` one of the generic glyph words (`gpu`, `docker`, `browser`...)? Then it is not a missing AWS icon."""
    import re
    return re.sub(r"[^a-z0-9]+", "", name.lower()) in HINTS


def render_diagram(data: dict, pack: Optional[Path]):
    """The grid-engine picture for a spec: (svg, nodes, groups, routes, canvas, notes, stats). Shared by the tool and the docs script."""
    idx = index(pack) if pack else []

    def resolve_icon(name: str) -> Optional[Tuple[Path, bool]]:
        hits = find(pack, name, "svg", 1, idx) if pack else []
        return (hits[0], any(k in str(hits[0]) for k in ("Resource-Icons", "General", "Res_"))) if hits else None

    def group_icon(style: str) -> Optional[Path]:
        stem = GROUP_ICON_FILES.get(style)
        return next(iter(pack.rglob(f"Architecture-Group-Icons*/{stem}_32.svg")), None) if (pack and stem) else None
    svg, nodes, groups, routes, canvas = render_svg(data, resolve_icon, group_icon)
    notes = [f"no official icon found for {n.get('icon')!r} (node {n['id']}); drawn with a generic tile instead" for n in data.get("nodes", [])
             if n.get("icon") and str(n["icon"]).strip().lower() not in ("none", "auto", "null") and not resolve_icon(str(n["icon"]))
             and not pick_hint(str(n["icon"]))]
    more, stats = review(nodes, groups, routes, canvas)
    return svg, nodes, groups, routes, canvas, notes + more, stats


# ------------------------------------------------------------------ the dependency diagram, from the code index
SKIP_TOP = {"tests", "test", "docs", "doc", "scripts", "examples", "example", "node_modules", "vendor", "build", "dist", "workspace", "migrations"}
SKIP_STEMS = {"__init__", "__main__", "conftest"}


def _is_source(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    return (parts[0] not in SKIP_TOP and not name.startswith("test_") and not name.endswith(("_test.py", ".test.js", ".test.ts", ".spec.ts"))
            and name.rsplit(".", 1)[0] not in SKIP_STEMS)


def _package_of(path: str, depth: int) -> str:
    """The node a file belongs to: its folder (to `depth` levels), or the module itself when it sits directly in the source root."""
    parts = path.split("/")
    dirs, stem = parts[:-1], parts[-1].rsplit(".", 1)[0]
    if len(dirs) >= depth:
        return "/".join(dirs[:depth])
    return "/".join(dirs + [stem])


def module_edges(sess, depth: int) -> Tuple[Dict[str, int], Counter]:
    """(files per node, import counts between nodes) from the knowledge-base imports; third-party imports and tests are ignored."""
    sess.kb_refresh()
    paths = [p for (p,) in sess.kb.db.execute("SELECT path FROM files") if _is_source(p)]
    keep = set(paths)
    top = {p.split("/")[0] for p in paths}
    files: Dict[str, int] = Counter()
    for p in paths:
        files[_package_of(p, depth)] += 1
    counts: Counter = Counter()
    for path, module in sess.kb.db.execute("SELECT path, module FROM imports"):
        if path not in keep:
            continue
        src = _package_of(path, depth)
        segs = module.replace("::", ".").lstrip(".").split(".")
        if segs[0] not in top and "/" not in module:
            continue
        dst = "/".join(segs[:depth])
        if dst and dst != src and dst in files:                      # only real nodes: `from pkg import x` at the root is not a package
            counts[(src, dst)] += 1
    return files, counts


def reduce_edges(edges: Set[Tuple[str, str]]) -> Set[Tuple[str, str]]:
    """Transitive reduction: drop A->C when A->B->C exists, so the picture shows structure rather than every import."""
    keep = set(edges)
    nodes = {x for e in edges for x in e}
    for a, c in edges:
        if any((a, b) in edges and (b, c) in edges for b in nodes if b not in (a, c)):
            keep.discard((a, c))
    return keep


def one_way(counts: Counter) -> Set[Tuple[str, str]]:
    """Where two packages import each other, keep the direction with more imports (the other is usually a type-only or lazy import)."""
    out: Set[Tuple[str, str]] = set()
    for (a, b), n in counts.items():
        back = counts.get((b, a), 0)
        if n > back or (n == back and a < b):
            out.add((a, b))
    return out


def imports_spec(sess) -> dict:
    """A grid-engine spec of the project's package dependencies, worked out from the code (so it cannot drift)."""
    sess.kb_refresh()
    top = Counter(p.split("/")[0] for (p,) in sess.kb.db.execute("SELECT path FROM files") if "/" in p and _is_source(p))
    depth = 2 if top and top.most_common(1)[0][1] > 0.5 * sum(top.values()) else 1        # one big package folder: look inside it
    files, counts = module_edges(sess, depth)
    edges = reduce_edges(one_way(counts))
    if not edges:
        return {"nodes": [], "edges": []}
    nodes = sorted({x for e in edges for x in e})
    indeg = Counter(b for _a, b in edges)
    shared = {n for n in nodes if len(nodes) >= 6 and indeg[n] >= 0.7 * (len(nodes) - 1)}      # a foundation almost everything uses: not drawn as arrows
    spec_nodes = [{"id": n, "label": n.split("/")[-1],
                   "sublabel": f"{files.get(n, 0)} file{'s' if files.get(n, 0) != 1 else ''}" + (" · used by almost everything" if n in shared else "")} for n in nodes]
    name = Path(sess.root).resolve().name
    return {"title": f"{name}: package dependencies (arrows = depends on)", "nodes": spec_nodes,
            "edges": [{"from": a, "to": b} for a, b in sorted(edges) if b not in shared]}
