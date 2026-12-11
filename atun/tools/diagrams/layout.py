"""A deterministic layout engine for architecture diagrams (enterprise, hybrid, multi-account).

Flow runs in COLUMNS (tiers). Groups are nested boxes around their members; sibling groups whose columns do not overlap may share
a vertical band, others stack, so boxes never overlap by construction. Edges are routed with right angles through the gutters
between columns, choosing the route that avoids other nodes; labels sit on the edge in a white pill, steps are numbered badges.
Output is a self-contained SVG (icons embedded). No Graphviz: the result is predictable, and testable as plain geometry."""
import base64
import itertools
import re
import textwrap
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from atun.tools.diagrams.glyphs import pick_glyph, tile_svg

ICON, NODE_W, PAD, TITLE_H, ROW_GAP, MARGIN, TOP = 64, 150, 18, 30, 30, 40, 70
FONT = "Helvetica, Arial, sans-serif"
INK = "#232F3E"
STYLES = {  # border, dash, fill, title colour
    "aws-cloud": ("#232F3E", "", "#FFFFFF", "#232F3E"), "region": ("#00A4A6", "6 4", "#FFFFFF", "#00A4A6"),
    "vpc": ("#8C4FFF", "", "#FBF8FF", "#8C4FFF"), "az": ("#545B64", "6 4", "#FFFFFF", "#545B64"),
    "public-subnet": ("#7AA116", "", "#F6FAEE", "#7AA116"), "private-subnet": ("#147EB4", "", "#EEF6FB", "#147EB4"),
    "security-group": ("#DD344C", "5 3", "#FFFFFF", "#DD344C"), "autoscaling": ("#ED7100", "5 3", "#FFFFFF", "#ED7100"),
    "corporate": ("#7D8998", "", "#F5F6F7", "#545B64"), "generic": ("#545B64", "", "#FFFFFF", "#545B64"),
}
ALIASES = {"cloud": "aws-cloud", "aws": "aws-cloud", "public": "public-subnet", "private": "private-subnet", "subnet": "private-subnet",
           "sg": "security-group", "asg": "autoscaling", "datacenter": "corporate", "on-prem": "corporate", "onprem": "corporate"}


@dataclass
class Box:
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0

    def inside(self, px: float, py: float, m: float = 0.0) -> bool:
        return self.x + m < px < self.x + self.w - m and self.y + m < py < self.y + self.h - m

    def overlaps(self, o: "Box", m: float = 0.0) -> bool:
        return not (self.x + self.w <= o.x + m or o.x + o.w <= self.x + m or self.y + self.h <= o.y + m or o.y + o.h <= self.y + m)

    def contains(self, o: "Box") -> bool:
        return self.x <= o.x and self.y <= o.y and self.x + self.w >= o.x + o.w and self.y + self.h >= o.y + o.h


@dataclass
class N:
    id: str
    label: List[str]
    sub: List[str] = field(default_factory=list)
    icon: Optional[Path] = None
    line_art: bool = False
    group: str = ""
    col: int = 0
    box: Box = field(default_factory=Box)
    glyph: str = ""                  # no official icon: a generated tile of the same size and style (see glyphs.py)

    @property
    def boxed(self) -> bool:
        """Neither an official icon nor a generated tile: a plain rounded box with the text INSIDE it (only if a caller turns tiles off)."""
        return self.icon is None and not self.glyph

    @property
    def body_h(self) -> float:
        """Height of the part lines attach to (the icon, or the whole box)."""
        return max(ICON, 15 * len(self.label) + 13 * len(self.sub) + 24) if self.boxed else ICON

    @property
    def height(self) -> float:
        return self.body_h if self.boxed else ICON + 8 + 15 * len(self.label) + 13 * len(self.sub) + 4

    @property
    def anchor_y(self) -> float:
        return self.box.y + self.body_h / 2

    @property
    def half(self) -> float:
        return (NODE_W - 12) / 2 + 2 if self.boxed else 36


@dataclass
class G:
    id: str
    label: str
    style: str
    parent: str = ""
    box: Box = field(default_factory=Box)
    c0: int = 10 ** 6
    c1: int = -1


@dataclass
class Placed:
    kind: str            # "n" | "g"
    ref: str
    c0: int
    c1: int
    w: float
    h: float
    y: float = 0.0


def _wrap(text: str, width: int = 20) -> List[str]:
    out: List[str] = []
    for part in str(text).split("\\n"):
        out += textwrap.wrap(part, width) or [""]
    return out[:3]


# ---------------------------------------------------------------------------- columns
def assign_columns(nodes: Dict[str, N], edges: List[dict]) -> None:
    """Columns from the main flow (longest path, cycles broken); supporting (dashed) links place their own nodes next to a neighbour."""
    fixed = {n.id for n in nodes.values() if n.col >= 0}
    main = [(str(e["from"]), str(e["to"])) for e in edges if e.get("style") != "dashed"]
    aux = [(str(e["from"]), str(e["to"])) for e in edges if e.get("style") == "dashed"]
    succ: Dict[str, List[str]] = {}
    for a, b in main:
        succ.setdefault(a, []).append(b)
    state: Dict[str, int] = {}
    back: set = set()

    def dfs(u: str) -> None:
        state[u] = 1
        for v in succ.get(u, []):
            if state.get(v) == 1:
                back.add((u, v))
            elif v not in state:
                dfs(v)
        state[u] = 2
    for nid in nodes:
        if nid not in state:
            dfs(nid)
    dag = [(a, b) for a, b in main if (a, b) not in back]
    col = {n.id: n.col for n in nodes.values() if n.col >= 0}
    in_main = {x for e in dag for x in e}
    for nid in nodes:
        if nid in in_main and nid not in col:
            col[nid] = 0
    changed = True
    while changed:
        changed = False
        for a, b in dag:
            if b not in fixed and col[b] < col[a] + 1:
                col[b] = col[a] + 1
                changed = True
    for _ in range(len(nodes)):                       # supporting-only nodes: one step beyond/before the node they talk to
        moved = False
        for a, b in aux:
            if a in col and b not in col:
                col[b] = col[a] + 1
                moved = True
            elif b in col and a not in col:
                col[a] = max(col[b] - 1, 0)
                moved = True
        if not moved:
            break
    for n in nodes.values():
        n.col = col.get(n.id, 0)


# ---------------------------------------------------------------------------- packing
def layout(spec: dict, resolve_icon: Callable[[str], Optional[Tuple[Path, bool]]]) -> Tuple[Dict[str, N], Dict[str, G], List[dict], Box, Dict[int, Tuple[float, float]]]:
    nodes: Dict[str, N] = {}
    for raw in spec.get("nodes", []):
        if not raw.get("id"):
            raise ValueError("every node needs an id")
        hint = str(raw.get("icon") or "")
        named = hint.strip().lower() not in ("", "none", "auto", "null")
        icon = resolve_icon(hint) if named else None
        label = str(raw.get("label", raw["id"]))
        glyph = "" if icon else pick_glyph(label, str(raw.get("sublabel") or ""), hint if named else "")
        nodes[str(raw["id"])] = N(str(raw["id"]), _wrap(raw.get("label", raw["id"])), _wrap(raw["sublabel"], 24)[:2] if raw.get("sublabel") else [],
                                  icon[0] if icon else None, bool(icon and icon[1]), str(raw.get("group") or ""),
                                  int(raw["col"]) if raw.get("col") is not None else -1, glyph=glyph)
    if not nodes:
        raise ValueError("the diagram needs nodes")
    groups: Dict[str, G] = {}
    for raw in spec.get("groups", []):
        if raw.get("id"):
            st = str(raw.get("style", "generic")).lower()
            st = ALIASES.get(st, st)
            groups[str(raw["id"])] = G(str(raw["id"]), str(raw.get("label", raw["id"])), st if st in STYLES else "generic", str(raw.get("parent") or ""))
    edges = list(spec.get("edges", []))
    for e in edges:
        if str(e.get("from")) not in nodes or str(e.get("to")) not in nodes:
            raise ValueError(f"edge {e.get('from')} -> {e.get('to')} refers to a node that does not exist")
    for n in nodes.values():
        if n.group and n.group not in groups:
            n.group = ""
    for g in groups.values():
        if g.parent not in groups:
            g.parent = ""
    assign_columns(nodes, edges)
    depth = 0
    for g0 in groups.values():
        d, p = 1, g0.parent
        while p:
            d, p = d + 1, groups[p].parent
        depth = max(depth, d)
    # column ranges of every group (over all descendants)
    for n in nodes.values():
        gid_up = n.group
        while gid_up and gid_up in groups:
            gg = groups[gid_up]
            gg.c0, gg.c1 = min(gg.c0, n.col), max(gg.c1, n.col)
            gid_up = gg.parent
    _ = depth
    empty = [g.id for g in groups.values() if g.c1 < 0]
    for gid in empty:
        del groups[gid]
    sizes: Dict[str, Tuple[float, List[Placed]]] = {}

    def pack(items: List[Placed]) -> float:
        items.sort(key=lambda p: (p.c0, -p.h, p.ref))
        placed: List[Placed] = []
        for it in items:
            y = 0.0
            for o in placed:
                if not (o.c1 < it.c0 or it.c1 < o.c0):          # shares a column: must not overlap vertically
                    y = max(y, o.y + o.h + ROW_GAP)
            it.y = y
            placed.append(it)
        return max((p.y + p.h for p in placed), default=0.0)

    def build(gid: str) -> Placed:
        g = groups[gid]
        kids = [build(c) for c in groups if groups[c].parent == gid]
        kids += [Placed("n", n.id, n.col, n.col, NODE_W, n.height) for n in nodes.values() if n.group == gid]
        content = pack(kids)
        sizes[gid] = (content, kids)
        return Placed("g", gid, g.c0, g.c1, 0, TITLE_H + PAD * 2 + content)
    top = [build(g) for g in groups if not groups[g].parent]
    top += [Placed("n", n.id, n.col, n.col, NODE_W, n.height) for n in nodes.values() if not n.group]
    pack(top)

    cols = sorted({n.col for n in nodes.values()})
    colx: Dict[int, float] = {}
    free: Dict[int, Tuple[float, float]] = {}                      # the empty gutter just left of each column (for edges)
    cursor = 0.0
    for i, c in enumerate(cols):
        if i:
            prev = cols[i - 1]
            ends = sum(1 for g in groups.values() if g.c1 == prev)
            starts = sum(1 for g in groups.values() if g.c0 == c)
            gap = 74 + PAD * (ends + starts)
            need = max((pill_width(e) for e in edges if str(e.get("label", "")) or str(e.get("step", ""))
                        if max(nodes[str(e["from"])].col, nodes[str(e["to"])].col) == c), default=0)
            gap = max(gap, int(1.5 * need) - 20 + PAD * (ends + starts))             # room for the label on a straight leg, not on a corner or a border
            free[c] = (cursor + PAD * ends + 12, cursor + gap - PAD * starts - 12)
            cursor += gap
        colx[c] = cursor
        cursor += NODE_W

    def place(items: List[Placed], x0: float, y0: float) -> None:
        for it in items:
            if it.kind == "n":
                n = nodes[it.ref]
                n.box = Box(x0 + colx[n.col], y0 + it.y, NODE_W, it.h)
            else:
                content, kids = sizes[it.ref]
                place(kids, x0, y0 + it.y + TITLE_H + PAD)
    left = MARGIN + PAD * (depth + 1)
    place(top, left, TOP + MARGIN)
    for c, (a, b) in list(free.items()):
        free[c] = (a + left, b + left)

    def fit(gid: str) -> Box:
        g = groups[gid]
        parts = [fit(c) for c in groups if groups[c].parent == gid] + [n.box for n in nodes.values() if n.group == gid]
        x0, y0 = min(b.x for b in parts) - PAD, min(b.y for b in parts) - PAD - TITLE_H
        x1, y1 = max(b.x + b.w for b in parts) + PAD, max(b.y + b.h for b in parts) + PAD
        g.box = Box(x0, y0, x1 - x0, y1 - y0)
        return g.box
    for gid in [g for g in groups if not groups[g].parent]:
        fit(gid)
    every = [n.box for n in nodes.values()] + [g.box for g in groups.values()]
    canvas = Box(0, 0, max(b.x + b.w for b in every) + MARGIN, max(b.y + b.h for b in every) + MARGIN)
    return nodes, groups, edges, canvas, free


# ---------------------------------------------------------------------------- routing
def route(nodes: Dict[str, N], edges: List[dict], free: Dict[int, Tuple[float, float]]) -> List[Tuple[dict, List[Tuple[float, float]]]]:
    """Right-angle paths between icons: horizontal out of the source, vertical in a gutter between columns, horizontal into the
    target. Among the gutters between the two columns the one whose legs avoid other nodes wins; edges leaving (or entering) the
    same icon are spread along its side, and parallel verticals are offset so nothing overlaps."""
    cols = sorted({n.col for n in nodes.values()})
    lanes: Dict[float, int] = {}
    out: List[Tuple[dict, List[Tuple[float, float]]]] = []
    boxes = {n.id: Box(n.box.x + 16, n.box.y - 2, NODE_W - 32, n.box.h + 4) for n in nodes.values()}

    def spread(by_node: Dict[str, List[int]], idx: int, node: str) -> float:
        group = by_node[node]
        k = group.index(idx)
        return (k - (len(group) - 1) / 2) * min(15.0, (ICON - 14) / max(len(group) - 1, 1))
    outs: Dict[str, List[int]] = {}
    ins: Dict[str, List[int]] = {}
    for i, e in enumerate(edges):
        outs.setdefault(str(e["from"]), []).append(i)
        ins.setdefault(str(e["to"]), []).append(i)
    for d, key in ((outs, "to"), (ins, "from")):          # order by where the other end is, so lines do not cross at the icon
        for lst in d.values():
            lst.sort(key=lambda i: nodes[str(edges[i][key])].box.y)

    def hit(ax: float, ay: float, bx: float, by: float, skip: Tuple[str, str]) -> int:
        n_hit = 0
        for nid, b in boxes.items():
            if nid in skip:
                continue
            if min(ax, bx) < b.x + b.w and max(ax, bx) > b.x and min(ay, by) < b.y + b.h and max(ay, by) > b.y:
                n_hit += 1
        return n_hit
    for i, e in enumerate(edges):
        a, b = nodes[str(e["from"])], nodes[str(e["to"])]
        acx, bcx = a.box.x + NODE_W / 2, b.box.x + NODE_W / 2
        ay = a.anchor_y + spread(outs, i, a.id)
        by = b.anchor_y + spread(ins, i, b.id)
        skip = (a.id, b.id)
        if a.col == b.col:                                       # same tier: leave on the right, come back in on the right
            gx = a.box.x + NODE_W + 30 + 10 * lanes.setdefault(round(a.box.x), 0)
            lanes[round(a.box.x)] += 1
            pts = [(acx + a.half, ay), (gx, ay), (gx, by), (bcx + b.half, by)]
        else:
            fwd = b.col > a.col
            sx, tx = (acx + a.half, bcx - b.half) if fwd else (acx - a.half, bcx + b.half)
            between = [c for c in cols if (a.col < c <= b.col if fwd else b.col < c <= a.col)]
            best: Optional[Tuple[Tuple[int, float], float]] = None
            for c in between:
                lo, hi = free.get(c, (min(sx, tx) - 20, min(sx, tx) + 20))
                gx = (lo + hi) / 2
                cost = (hit(sx, ay, gx, ay, skip) + hit(gx, by, tx, by, skip) + hit(gx, ay, gx, by, skip), abs(gx - sx) + abs(gx - tx))
                if best is None or cost < best[0]:
                    best = (cost, gx)
            gx = best[1] if best else (sx + tx) / 2
            if best is None or best[0][0] > 0:                       # every straight-through route hits an icon: go over the top instead
                lo_c, hi_c = min(a.col, b.col), max(a.col, b.col)
                span = [n.box for n in nodes.values() if lo_c <= n.col <= hi_c]
                cy = min(bx.y for bx in span) - 18
                ch = round(cy)
                kk = lanes.get(float(ch), 0)
                lanes[float(ch)] = kk + 1
                cy -= 9 * kk
                x1, x2 = (sx + 16, tx - 16) if fwd else (sx - 16, tx + 16)
                out.append((e, [(sx, ay), (x1, ay), (x1, cy), (x2, cy), (x2, by), (tx, by)]))
                continue
            k = lanes.get(gx, 0)
            lanes[gx] = k + 1
            gx += ((k + 1) // 2) * 9 * (1 if k % 2 else -1)         # 0, +9, -9, +18 ... parallel lanes
            pts = [(sx, ay), (gx, ay), (gx, by), (tx, by)]
        out.append((e, [p for k, p in enumerate(pts) if k == 0 or p != pts[k - 1]]))
    return out


# ---------------------------------------------------------------------------- SVG
def _data_uri(path: Path) -> str:
    mime = "image/svg+xml" if path.suffix.lower() == ".svg" else "image/png"
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()


def render_svg(spec: dict, resolve_icon: Callable[[str], Optional[Tuple[Path, bool]]],
               group_icon: Callable[[str], Optional[Path]] = lambda s: None) -> Tuple[str, Dict[str, N], Dict[str, G], List[Tuple[dict, List[Tuple[float, float]]]], Box]:
    nodes, groups, edges, canvas, free = layout(spec, resolve_icon)
    routes = route(nodes, edges, free)
    title = escape(str(spec.get("title", "")))
    o: List[str] = [f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="{canvas.w:.0f}" height="{canvas.h:.0f}" '
                    f'viewBox="0 0 {canvas.w:.0f} {canvas.h:.0f}" font-family="{FONT}">',
                    '<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse">'
                    f'<path d="M0,0 L10,5 L0,10 z" fill="{INK}"/></marker></defs>', '<rect width="100%" height="100%" fill="white"/>']
    if title:
        o.append(f'<text x="{canvas.w / 2:.0f}" y="40" text-anchor="middle" font-size="22" font-weight="bold" fill="{INK}">{title}</text>')

    def depth_of(g: G) -> int:
        d = 0
        while g.parent:
            g, d = groups[g.parent], d + 1
        return d
    for g in sorted(groups.values(), key=depth_of):
        border, dash, fill, tcol = STYLES[g.style]
        b = g.box
        o.append(f'<rect x="{b.x:.1f}" y="{b.y:.1f}" width="{b.w:.1f}" height="{b.h:.1f}" fill="{fill}" stroke="{border}" stroke-width="1.6"'
                 + (f' stroke-dasharray="{dash}"' if dash else "") + "/>")
        gi = group_icon(g.style)
        if g.style == "corporate" and not re.search(r"corporate|data ?cent|on.?prem|office|\bhq\b|campus|headquarters", g.label, re.I):
            gi = None                                          # the building means a corporate network: not a browser or a laptop
        tx = b.x + 12
        if gi is not None:
            o.append(f'<image x="{b.x + 6:.1f}" y="{b.y + 4:.1f}" width="24" height="24" xlink:href="{_data_uri(gi)}"/>')
            tx = b.x + 36
        o.append(f'<text x="{tx:.1f}" y="{b.y + 21:.1f}" font-size="13" font-weight="bold" fill="{tcol}">{escape(g.label)}</text>')
    for e, pts in routes:
        d = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in pts)
        o.append(f'<path d="{d}" fill="none" stroke="#545B64" stroke-width="1.6"' + (' stroke-dasharray="6 4"' if e.get("style") == "dashed" else "")
                 + ' marker-end="url(#ah)"' + (' marker-start="url(#ah)"' if e.get("both") else "") + ' stroke-linejoin="round"/>')
    for n in nodes.values():
        cx = n.box.x + NODE_W / 2
        if n.boxed:                                            # plain box, text inside (only without an icon AND without a generated tile)
            bw = NODE_W - 12
            o.append(f'<rect x="{cx - bw / 2:.1f}" y="{n.box.y:.1f}" width="{bw}" height="{n.body_h:.1f}" rx="8" fill="#F2F3F3" stroke="{INK}" stroke-width="1.3"/>')
            y = n.box.y + (n.body_h - 15 * len(n.label) - 13 * len(n.sub)) / 2 + 12
            for line in n.label:
                o.append(f'<text x="{cx:.1f}" y="{y:.1f}" text-anchor="middle" font-size="12" font-weight="bold" fill="{INK}">{escape(line)}</text>')
                y += 15
            for line in n.sub:
                o.append(f'<text x="{cx:.1f}" y="{y:.1f}" text-anchor="middle" font-size="10" fill="#545B64">{escape(line)}</text>')
                y += 13
            continue
        ix, iy = cx - ICON / 2, n.box.y
        if n.glyph:
            o.append(tile_svg(ix, iy, ICON, n.glyph))
        elif n.line_art:
            o.append(f'<rect x="{ix:.1f}" y="{iy:.1f}" width="{ICON}" height="{ICON}" fill="{INK}"/>')
        if n.icon is not None:
            o.append(f'<image x="{ix:.1f}" y="{iy:.1f}" width="{ICON}" height="{ICON}" xlink:href="{_data_uri(n.icon)}"/>')
        y = iy + ICON + 16
        for line in n.label:
            o.append(f'<text x="{cx:.1f}" y="{y:.1f}" text-anchor="middle" font-size="12" font-weight="bold" fill="{INK}">{escape(line)}</text>')
            y += 15
        for line in n.sub:
            o.append(f'<text x="{cx:.1f}" y="{y:.1f}" text-anchor="middle" font-size="10" fill="#545B64">{escape(line)}</text>')
            y += 13
    for e, mx, my, width in place_pills(nodes, routes, groups):         # labels and step badges on top of everything
        text = str(e.get("label", ""))
        step = str(e.get("step", ""))
        o.append(f'<rect x="{mx - width / 2:.1f}" y="{my - 11:.1f}" width="{width:.1f}" height="22" rx="11" fill="white" stroke="#C5CEDB"/>')
        tx = mx - width / 2 + 8
        if step:
            o.append(f'<circle cx="{tx + 7:.1f}" cy="{my:.1f}" r="8" fill="{INK}"/>'
                     f'<text x="{tx + 7:.1f}" y="{my + 3.6:.1f}" text-anchor="middle" font-size="10" font-weight="bold" fill="white">{escape(step)}</text>')
            tx += 20
        if text:
            o.append(f'<text x="{tx:.1f}" y="{my + 4:.1f}" font-size="11" fill="{INK}">{escape(text)}</text>')
    o.append("</svg>")
    return "\n".join(o), nodes, groups, routes, canvas


PILL_H = 22


def _merge_collinear(pts: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for p in pts:
        if len(out) >= 2 and ((abs(out[-2][1] - out[-1][1]) < 0.5 and abs(out[-1][1] - p[1]) < 0.5) or (abs(out[-2][0] - out[-1][0]) < 0.5 and abs(out[-1][0] - p[0]) < 0.5)):
            out[-1] = p
        else:
            out.append(p)
    return out


def _label_runs(pts: List[Tuple[float, float]], jog: float = 18.0) -> List[Tuple[float, float]]:
    """The path as the label sees it: collinear pieces merged, and a small vertical jog (the few pixels lines leaving one icon are spread by) ignored,
    so `----|__` with a 8px step is one straight run long enough for a label rather than two halves that are each too short."""
    pts = _merge_collinear(pts)
    out: List[Tuple[float, float]] = [pts[0]]
    i = 1
    while i < len(pts):
        if (0 < i < len(pts) - 2 and abs(pts[i][1] - pts[i - 1][1]) < 0.5 and abs(pts[i][0] - pts[i + 1][0]) < 0.5
                and abs(pts[i + 1][1] - pts[i][1]) <= jog and abs(pts[i + 2][1] - pts[i + 1][1]) < 0.5):
            y = pts[i][1]
            out.append((pts[i + 2][0], y))                       # keep the run at the height of its first leg, straight through the jog
            i += 3
            continue
        out.append(pts[i])
        i += 1
    return _merge_collinear(out)


def pill_width(e: dict) -> float:
    text, step = str(e.get("label", "")), str(e.get("step", ""))
    return 7 * len(text) + (24 if step else 0) + 12


def place_pills(nodes: Dict[str, N], routes: List[Tuple[dict, List[Tuple[float, float]]]],
                groups: Optional[Dict[str, G]] = None) -> List[Tuple[dict, float, float, float]]:
    """Where each edge label (and step badge) goes: (edge, centre x, centre y, width). Candidates run along the edge's segments, longest and horizontal first,
    at the middle and at both sides of it; a spot is taken only if the pill touches no other pill, no icon or its caption, and keeps clear of the arrowhead.
    When every spot is taken the pill is pushed up or down until it is free: labels never sit on top of each other."""
    blockers = [Box(n.box.x + (NODE_W - (ICON + 40)) / 2, n.box.y - 3, ICON + 40, n.height + 6) for n in nodes.values()]
    blockers += [Box(g.box.x, g.box.y, g.box.w, TITLE_H) for g in (groups or {}).values()]       # a group's title strip: a label must not hide its name
    taken: List[Box] = []
    out: List[Tuple[dict, float, float, float]] = []

    def free(b: Box) -> bool:
        return not any(b.overlaps(t, 3) for t in taken) and not any(b.overlaps(k, 0) for k in blockers)

    def at(cx: float, cy: float, w: float) -> Box:
        return Box(cx - w / 2, cy - PILL_H / 2, w, PILL_H)
    todo = [(e, pts) for e, pts in routes if str(e.get("label", "")) or str(e.get("step", ""))]
    todo.sort(key=lambda r: (-pill_width(r[0]), r[0].get("step", "")))      # the widest labels choose first: they have the fewest places that fit
    chosen: Dict[int, Tuple[float, float, float]] = {}
    for e, pts in todo:
        w = pill_width(e)
        pts = _label_runs(pts)                                            # one straight line stored as two halves (or with a tiny jog) counts as one run
        segs = [(p, q) for p, q in zip(pts, pts[1:], strict=False)]
        horizontal = [sg for sg in segs if abs(sg[0][1] - sg[1][1]) < 0.5]
        order = sorted(horizontal, key=lambda sg: -abs(sg[0][0] - sg[1][0])) + sorted([sg for sg in segs if sg not in horizontal],
                                                                                    key=lambda sg: -abs(sg[0][1] - sg[1][1]))
        spots: List[Tuple[float, float]] = []
        for (x0, y0), (x1, y1) in order:
            length = abs(x1 - x0) + abs(y1 - y0)
            lo = 14 + (w / 2 if y0 == y1 else PILL_H / 2)              # keep clear of the arrowhead and of the corner it leaves
            if length < 2 * lo:
                continue
            for t in (0.5, 0.35, 0.65, 0.25, 0.75):
                d = max(lo, min(length - lo, t * length))
                spots.append((x0 + (x1 - x0) * d / length, y0 + (y1 - y0) * d / length))
        if not spots:
            (x0, y0), (x1, y1) = max(segs, key=lambda sg: abs(sg[0][0] - sg[1][0]) + abs(sg[0][1] - sg[1][1]))
            spots = [((x0 + x1) / 2, (y0 + y1) / 2)]
        spot = next(((cx, cy) for cx, cy in spots if free(at(cx, cy, w))), None)
        if spot is None:                                                 # push the first choice up or down until it is free
            cx, cy = spots[0]
            for k in range(1, 12):
                for dy in ((-1) ** k * ((k + 1) // 2) * (PILL_H + 4),):
                    if free(at(cx, cy + dy, w)):
                        spot = (cx, cy + dy)
                        break
                if spot:
                    break
            spot = spot or spots[0]
        taken.append(at(spot[0], spot[1], w))
        chosen[id(e)] = (spot[0], spot[1], w)
    for e, _pts in routes:
        if id(e) in chosen:
            cx, cy, w = chosen[id(e)]
            out.append((e, cx, cy, w))
    return out


# ---------------------------------------------------------------------------- automatic review
def review(nodes: Dict[str, N], groups: Dict[str, G], routes: List[Tuple[dict, List[Tuple[float, float]]]], canvas: Box) -> Tuple[List[str], Dict[str, int]]:
    """Defects of the finished layout, measured on the geometry: (human-readable notes, counts)."""
    stats = {"overlaps": 0, "through_nodes": 0, "crossings": 0, "unlabeled": 0, "label_clashes": 0}
    boxes = {n.id: Box(n.box.x + 16, n.box.y, NODE_W - 32, n.box.h) for n in nodes.values()}
    ids = list(boxes)
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            if boxes[ids[i]].overlaps(boxes[ids[j]]):
                stats["overlaps"] += 1
    gl = list(groups.values())
    for i in range(len(gl)):
        for j in range(i + 1, len(gl)):
            ga, gb = gl[i], gl[j]
            related = ga.id == gb.parent or gb.id == ga.parent
            if not related and ga.box.overlaps(gb.box) and not ga.box.contains(gb.box) and not gb.box.contains(ga.box):
                stats["overlaps"] += 1
    segs: List[Tuple[int, Tuple[float, float], Tuple[float, float]]] = []
    for k, (e, pts) in enumerate(routes):
        for p, q in zip(pts, pts[1:], strict=False):
            segs.append((k, p, q))
            for nid, b in boxes.items():
                if nid in (str(e["from"]), str(e["to"])):
                    continue
                if min(p[0], q[0]) < b.x + b.w and max(p[0], q[0]) > b.x and min(p[1], q[1]) < b.y + b.h and max(p[1], q[1]) > b.y:
                    stats["through_nodes"] += 1
    for (k1, a1, b1), (k2, a2, b2) in itertools.combinations(segs, 2):
        if k1 != k2 and _cross(a1, b1, a2, b2):
            stats["crossings"] += 1
    pills = [Box(mx - w / 2, my - PILL_H / 2, w, PILL_H) for _e, mx, my, w in place_pills(nodes, routes, groups)]
    stats["label_clashes"] = sum(1 for i in range(len(pills)) for j in range(i + 1, len(pills)) if pills[i].overlaps(pills[j]))
    notes: List[str] = []
    if stats["label_clashes"]:
        notes.append(f"{stats['label_clashes']} edge labels overlap: shorten the labels or move nodes to other columns with `col`")
    if stats["overlaps"]:
        notes.append(f"{stats['overlaps']} overlapping boxes (report this as a bug)")
    if stats["through_nodes"]:
        notes.append(f"{stats['through_nodes']} line segments pass behind other icons: give those nodes a `col` hint or reorder")
    ratio = canvas.w / canvas.h if canvas.h else 1.0
    if len(nodes) > 5 and (ratio > 3.2 or ratio < 0.45):
        notes.append(f"the picture is very {'wide' if ratio > 1 else 'tall'} ({canvas.w:.0f}x{canvas.h:.0f}); use `col` hints to rebalance")
    if len(nodes) > 18:
        notes.append(f"{len(nodes)} nodes is a lot for one picture: split into a context diagram and detail diagrams")
    if len(nodes) > 8 and not groups:
        notes.append("no groups: wrap related services in groups (VPC, subnets, AZs, corporate network)")
    return notes, stats


def _cross(a: Tuple[float, float], b: Tuple[float, float], c: Tuple[float, float], d: Tuple[float, float]) -> bool:
    """Proper crossing of two axis-parallel segments (touching ends do not count)."""
    def sgn(v: float) -> int:
        return (v > 1e-6) - (v < -1e-6)
    o1 = sgn((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]))
    o2 = sgn((b[0] - a[0]) * (d[1] - a[1]) - (b[1] - a[1]) * (d[0] - a[0]))
    o3 = sgn((d[0] - c[0]) * (a[1] - c[1]) - (d[1] - c[1]) * (a[0] - c[0]))
    o4 = sgn((d[0] - c[0]) * (b[1] - c[1]) - (d[1] - c[1]) * (b[0] - c[0]))
    return o1 != o2 and o3 != o4 and 0 not in (o1, o2, o3, o4)
