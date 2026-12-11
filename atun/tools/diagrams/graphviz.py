"""The Graphviz engine (spec "engine": "graphviz") for free-form graphs where columns and lanes do not fit, with a layout search.

Layout search for Graphviz diagrams: render several variants (direction, edge routing, spacing, whether supporting links
shape the layout) and keep the one that scores best on measurable defects of the rendered SVG: edges crossing each other,
edges running through other nodes or over group titles, a very tall/wide picture. Works for any spec the diagram tools build,
from a 3-box sketch to a hybrid multi-account estate, because it measures the result instead of trusting one layout."""
import itertools
import math
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from atun.tools.diagrams.icons import find, index
from atun.tools.diagrams.layout import ALIASES as STYLE_ALIASES
from atun.tools.diagrams.layout import STYLES

NS = {"s": "http://www.w3.org/2000/svg"}
Pt = Tuple[float, float]


@dataclass(frozen=True)
class Variant:
    direction: str = "LR"
    splines: str = "spline"
    spacing: str = "normal"          # tight | normal | wide
    aux_constrains: bool = True      # dashed/supporting edges influence ranking?

    def label(self) -> str:
        return f"{self.direction}/{self.splines}/{self.spacing}" + ("" if self.aux_constrains else "/aux-free")


def variants(direction: Optional[str], n_edges: int) -> List[Variant]:
    dirs = ["LR", "TB"]                                      # a requested direction is only a preference (see best_layout)
    out = [Variant(d, sp, spc, aux) for d, sp, spc, aux in itertools.product(dirs, ("spline", "polyline"), ("tight", "normal"), (True, False))]
    return out if n_edges else out[:2]


# ------------------------------------------------------------------ measuring a rendered SVG
def _nums(s: str) -> List[float]:
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?(?:e-?\d+)?", s)]


def _bezier(p: List[Pt], steps: int = 10) -> List[Pt]:
    out: List[Pt] = []
    if len(p) >= 4 and (len(p) - 1) % 3 == 0:
        for k in range(0, len(p) - 1, 3):
            a, b, c, d = p[k:k + 4]
            for i in range(steps + 1):
                t = i / steps
                u = 1 - t
                out.append((u ** 3 * a[0] + 3 * u * u * t * b[0] + 3 * u * t * t * c[0] + t ** 3 * d[0],
                            u ** 3 * a[1] + 3 * u * u * t * b[1] + 3 * u * t * t * c[1] + t ** 3 * d[1]))
        return out
    return p


def _intersect(a: Pt, b: Pt, c: Pt, d: Pt) -> bool:
    def ccw(p: Pt, q: Pt, r: Pt) -> bool:
        return (r[1] - p[1]) * (q[0] - p[0]) > (q[1] - p[1]) * (r[0] - p[0])
    return ccw(a, c, d) != ccw(b, c, d) and ccw(a, b, c) != ccw(a, b, d)


@dataclass
class Metrics:
    width: float = 0.0
    height: float = 0.0
    crossings: int = 0
    through_nodes: int = 0
    over_titles: int = 0
    score: float = 0.0


def measure(svg_text: str) -> Metrics:
    m = Metrics()
    try:
        root = ET.fromstring(svg_text.split("?>", 1)[-1] if svg_text.startswith("<?xml") else svg_text)
    except ET.ParseError:
        m.score = 1e9
        return m
    vb = _nums(root.get("viewBox", "0 0 0 0"))
    m.width, m.height = (vb[2], vb[3]) if len(vb) == 4 else (0.0, 0.0)
    nodes: Dict[str, Tuple[float, float, float, float]] = {}
    titles: List[Tuple[float, float, float, float]] = []
    edges: List[Tuple[str, str, List[Pt]]] = []

    def tag(e) -> str:
        return e.tag.split("}")[-1]
    for g in root.iter():
        if tag(g) != "g":
            continue
        cls = g.get("class", "")
        title = next((t.text or "" for t in g if tag(t) == "title"), "")
        if cls == "node":
            xs: List[float] = []
            ys: List[float] = []
            for el in g.iter():
                if tag(el) == "polygon" and el.get("points"):
                    n = _nums(el.get("points", ""))
                    xs += n[0::2]
                    ys += n[1::2]
                elif tag(el) == "image" and el.get("x"):
                    x, y, w, h = (float(el.get(k, "0").replace("px", "")) for k in ("x", "y", "width", "height"))
                    xs += [x, x + w]
                    ys += [y, y + h]
            if xs:
                nodes[title] = (min(xs), min(ys), max(xs), max(ys))
        elif cls == "cluster":
            for el in g:
                if tag(el) == "text":
                    x, y = float(el.get("x", "0")), float(el.get("y", "0"))
                    w = 7.5 * len("".join(el.itertext()))
                    titles.append((x, y - 13, x + w, y + 4))
        elif cls == "edge":
            path = next((el for el in g if tag(el) == "path"), None)
            if path is None:
                continue
            nums = _nums(path.get("d", ""))
            pts = list(zip(nums[0::2], nums[1::2], strict=False))
            a, _, b = title.replace("&#45;", "-").replace("&gt;", ">").partition("->")
            edges.append((a.split(":")[0], b.split(":")[0], _bezier(pts)))
    # edges crossing each other (edges that share a node are expected to meet)
    for (a1, b1, p1), (a2, b2, p2) in itertools.combinations(edges, 2):
        if {a1, b1} & {a2, b2}:
            continue
        hit = any(_intersect(p1[i], p1[i + 1], p2[j], p2[j + 1]) for i in range(len(p1) - 1) for j in range(len(p2) - 1))
        m.crossings += 1 if hit else 0
    # edges through nodes that are not their own ends, and over group titles
    for a, b, pts in edges:
        inner = pts[max(len(pts) // 8, 1): len(pts) - max(len(pts) // 8, 1)]
        for name, (x0, y0, x1, y1) in nodes.items():
            if name in (a, b):
                continue
            if any(x0 + 4 < x < x1 - 4 and y0 + 4 < y < y1 - 4 for x, y in inner):
                m.through_nodes += 1
        for x0, y0, x1, y1 in titles:
            if any(x0 < x < x1 and y0 < y < y1 for x, y in pts):
                m.over_titles += 1
    ratio = (m.width / m.height) if m.height else 1.0
    aspect = 0.0 if 1.2 <= ratio <= 2.4 else 14 * abs(math.log(ratio / (1.2 if ratio < 1.2 else 2.4)))
    area = m.width * m.height / 1_000_000
    m.score = 10 * m.crossings + 35 * m.through_nodes + 20 * m.over_titles + aspect + max(area - 1.5, 0) * 6 + area * 1.5
    return m


# ------------------------------------------------------------------ the search
def best_layout(build: Callable[[Variant], str], direction: Optional[str], n_edges: int, cwd: Optional[Path], dot_exe: str,
                timeout: int = 60) -> Tuple[str, Variant, Metrics, int]:
    """Try the variants; returns (dot text, variant, metrics, how many variants rendered). Raises ValueError if none render."""
    best: Optional[Tuple[str, Variant, Metrics]] = None
    tried = 0
    last_err = ""
    for v in variants(direction, n_edges):
        dot = build(v)
        r = subprocess.run([dot_exe, "-Tsvg"], input=dot, text=True, capture_output=True, timeout=timeout, cwd=cwd)
        if r.returncode != 0 or "<svg" not in r.stdout:
            last_err = r.stderr.strip()[:300]
            continue
        tried += 1
        met = measure(r.stdout)
        if direction in ("LR", "TB") and v.direction != direction:
            met.score += 8                                   # the author's preferred direction wins unless the other is clearly better
        if best is None or met.score < best[2].score:
            best = (dot, v, met)
    if best is None:
        raise ValueError("graphviz rejected the diagram: " + last_err)
    return best[0], best[1], best[2], tried


# ------------------------------------------------------------------ building the DOT text
def _esc(t: object) -> str:
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _html(lines: List[str], size: int = 11, bold_first: bool = False) -> str:
    return "<BR/>".join(f"<B>{_esc(l)}</B>" if (bold_first and k == 0) else _esc(l) for k, l in enumerate(lines))


def build_dot(spec: dict, fmt: str, pack: Optional[Path], variant: Optional[Variant] = None) -> Tuple[str, List[str]]:
    """DOT text from {title, direction, groups:[{id,label,style?,parent?}], nodes:[{id,label,icon?,group?}], edges:[{from,to,label?,step?,style?}]}.
    Icon nodes are an HTML table (icon above, label below) so every icon has the same size; groups follow AWS conventions."""
    notes: List[str] = []
    idx = index(pack) if pack else []
    nodes: Dict[str, dict] = {}
    for n in spec.get("nodes", []):
        if not n.get("id"):
            raise ValueError("every node needs an id")
        nodes[str(n["id"])] = n
    if not nodes:
        raise ValueError("the diagram needs nodes")
    image_fmt = "svg" if fmt == "svg" else "png"
    variant = variant or Variant(direction="TB" if str(spec.get("direction", "LR")).upper() == "TB" else "LR")
    direction = variant.direction
    nodesep, ranksep = {"tight": (0.4, 0.8), "normal": (0.55, 1.1), "wide": (0.8, 1.5)}[variant.spacing]
    title = _esc(spec.get("title", ""))
    lines = ["digraph G {",
             f'  rankdir={direction}; newrank=true; compound=true; splines={variant.splines}; nodesep={nodesep}; ranksep={ranksep}; pad=0.4; bgcolor="white";',
             f'  fontname="Helvetica"; fontsize=20; labelloc=t; label=<<B>{title}</B>>;' if title else "  fontname=\"Helvetica\";",
             '  node [fontname="Helvetica", fontsize=11, fontcolor="#232F3E"];',
             '  edge [fontname="Helvetica", fontsize=10, color="#545B64", fontcolor="#232F3E", penwidth=1.4, arrowsize=0.8];']

    def node_line(n: dict, indent: str) -> str:
        label_lines = str(n.get("label", n["id"])).split("\n")
        sub = n.get("sublabel")
        icon = n.get("icon")
        if icon:
            hits = find(pack, str(icon), image_fmt, 1, idx) if pack else []
            if hits:
                rel = hits[0].relative_to(pack) if pack else hits[0]
                txt = _html(label_lines, bold_first=True) + (f'<BR/><FONT POINT-SIZE="9" COLOR="#545B64">{_esc(sub)}</FONT>' if sub else "")
                line_art = any(k in str(hits[0]) for k in ("Resource-Icons", "General", "Res_"))      # white line art on transparent: needs a dark tile
                bg = ' BGCOLOR="#232F3E"' if line_art else ""
                return (f'{indent}"{n["id"]}" [shape=plain, label=<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0" CELLPADDING="2">'
                        f'<TR><TD WIDTH="64" HEIGHT="64" FIXEDSIZE="TRUE"{bg}><IMG SRC="{rel}" SCALE="TRUE"/></TD></TR>'
                        f'<TR><TD>{txt}</TD></TR></TABLE>>];')
            notes.append(f"no official icon found for {icon!r} (node {n['id']}); drawn as a box")
        txt = _html(label_lines, bold_first=True) + (f'<BR/><FONT POINT-SIZE="9" COLOR="#545B64">{_esc(sub)}</FONT>' if sub else "")
        return (f'{indent}"{n["id"]}" [shape=plain, label=<<TABLE BORDER="1" COLOR="#232F3E" CELLBORDER="0" CELLSPACING="0" CELLPADDING="8" '
                f'BGCOLOR="#F2F3F3" STYLE="rounded"><TR><TD>{txt}</TD></TR></TABLE>>];')
    groups = {str(g["id"]): g for g in spec.get("groups", []) if g.get("id")}

    def emit_group(gid: str, depth: int) -> List[str]:
        g = groups[gid]
        raw = str(g.get("style", "generic")).lower()
        key = STYLE_ALIASES.get(raw, raw)
        color, dashed, fill, _title = STYLES[key if key in STYLES else "generic"]
        dash, width = ("dashed" if dashed else "solid"), 1.5
        ind = "  " * (depth + 1)
        out = [f'{ind}subgraph "cluster_{gid}" {{',
               f'{ind}  label=<<B>{_esc(g.get("label", gid))}</B>>; labeljust=l; fontsize=12; fontcolor="{color}"; color="{color}"; '
               f'style="{dash},filled"; fillcolor="{fill}"; penwidth={width}; margin=16;']
        out += [node_line(n, ind + "  ") for n in nodes.values() if str(n.get("group")) == gid]
        for child, cg in groups.items():
            if str(cg.get("parent")) == gid:
                out += emit_group(child, depth + 1)
        return out + [f"{ind}}}"]
    for gid, g in groups.items():
        if not g.get("parent"):
            lines += emit_group(gid, 0)
    lines += [node_line(n, "  ") for n in nodes.values() if str(n.get("group")) not in groups]
    for e in spec.get("edges", []):
        a, b = str(e.get("from")), str(e.get("to"))
        if a not in nodes or b not in nodes:
            raise ValueError(f"edge {a} -> {b} refers to a node that does not exist")
        text = " ".join(x for x in (f"<B>{_esc(e['step'])}</B>" if e.get("step") else "", _esc(e["label"]) if e.get("label") else "") if x)
        attrs = []
        if text:                                             # a white box behind the text keeps lines from running through it
            attrs.append(f'label=<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0" CELLPADDING="1" BGCOLOR="white"><TR><TD>{text}</TD></TR></TABLE>>')
        if e.get("style") == "dashed":
            attrs.append('style=dashed')
            if not variant.aux_constrains:
                attrs.append("constraint=false")             # supporting links do not bend the main flow
        if e.get("both"):
            attrs.append('dir=both')
        lines.append(f'  "{a}" -> "{b}"' + (f' [{", ".join(attrs)}]' if attrs else "") + ";")
    return "\n".join(lines + ["}"]), notes


def render_dot(dot_text: str, out: Path, cwd: Optional[Path] = None) -> None:
    fmt = out.suffix.lower().lstrip(".")
    if fmt not in ("png", "svg", "pdf"):
        raise ValueError("use a .png, .svg or .pdf file name")
    dot = shutil.which("dot")
    if not dot:
        raise ValueError("graphviz (dot) is not installed")
    r = subprocess.run([dot, f"-T{fmt}", "-o", str(out)], input=dot_text, text=True, capture_output=True, timeout=60, cwd=cwd)
    if r.returncode != 0:
        raise ValueError("graphviz rejected the diagram: " + r.stderr.strip()[:300])


def draw(data: dict, fmt: str, pack: Optional[Path]) -> Tuple[str, Variant, Metrics, int, List[str]]:
    """Search the layouts for a spec: (dot text, chosen variant, its metrics, variants tried, notes such as icons not found)."""
    dot_exe = shutil.which("dot")
    if not dot_exe:
        raise ValueError("graphviz (dot) is not installed")
    requested = str(data["direction"]).upper() if data.get("direction") else None
    build_dot(data, fmt, pack)                                       # validates the spec before searching
    dot_text, variant, metrics, tried = best_layout(lambda v: build_dot(data, fmt, pack, v)[0], requested, len(data.get("edges", [])), pack, dot_exe)
    return dot_text, variant, metrics, tried, build_dot(data, fmt, pack, variant)[1]
