"""Charts and flow diagrams as SVG (no plotting library): bar, stacked, hbar, line, area, pie, donut, and `A -> B -> C` flows.

Data is plain text, one row per line, first column = label, the other columns = series (a header row naming the series is optional):

    Quarter, 2025, 2026          <- header (optional)
    Q1, 120, 150
    Q2, 140, 180

`svg_to_png` makes a PNG for Word documents: cairosvg when installed, else headless Chromium, else None (the caller then writes a table)."""
import html
import math
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple

W, H = 640, 320
FONT = 'font-family="Segoe UI, Helvetica, Arial, sans-serif"'
INK, MUTED, GRID = "#1f2937", "#64748b", "#e5e7eb"
EXTRA = ["#2563EB", "#D97706", "#7C3AED", "#DC2626", "#0D9488", "#475569", "#16A34A", "#DB2777"]
CHARTS = ("bar", "stacked", "hbar", "line", "area", "pie", "donut")


def esc(s: object) -> str:
    return html.escape(str(s), quote=True)


def num(s: str) -> Optional[float]:
    t = re.sub(r"[,$€£%\s]", "", s.strip()) if s else ""
    try:
        return float(t)
    except ValueError:
        return None


def _yearlike(c: str) -> bool:
    return bool(re.fullmatch(r"(19|20)\d\d", c.strip()))


def parse_data(body: str, header: Optional[bool] = None) -> Tuple[List[str], List[str], List[List[float]]]:
    """-> (series names, category labels, values[series][category]). `header` forces/forbids a header row (default: detected).
    Raises ValueError when there is nothing numeric."""
    lines = [ln for ln in (x.strip() for x in body.strip().splitlines()) if ln and not re.fullmatch(r"[|\s:\-]+", ln)]
    if not lines:
        raise ValueError("chart has no data")
    delim = "|" if "|" in lines[0] else "\t" if "\t" in lines[0] else ","
    rows = [[c.strip() for c in ln.strip("|").split(delim)] for ln in lines]
    head: List[str] = []
    detected = len(rows) > 1 and len(rows[0]) > 1 and (
        all(num(c) is None for c in rows[0][1:])
        or (all(_yearlike(c) for c in rows[0][1:]) and not all(_yearlike(c) for c in rows[1][1:])))     # `Month, 2025, 2026` names series
    if (detected if header is None else header and len(rows) > 1):
        head, rows = rows[0][1:], rows[1:]
    cats, cols = [], max((len(r) for r in rows), default=0) - 1
    vals: List[List[float]] = [[] for _ in range(max(cols, 0))]
    for r in rows:
        cats.append(r[0])
        for j in range(cols):
            v = num(r[j + 1]) if j + 1 < len(r) else None
            vals[j].append(0.0 if v is None else v)
    if not cats or not vals or not any(any(v) for v in vals):
        raise ValueError("chart needs rows like `label, value`")
    names = (head + [f"Series {i + 1}" for i in range(len(vals))])[:len(vals)] if head or len(vals) > 1 else [""]
    return names, cats, vals


PALETTES = {                                                   # named colour sets for charts: `palette=vivid` on a chart, or `palette: vivid` in the front matter
    "vivid": ["#2563EB", "#F59E0B", "#10B981", "#EF4444", "#8B5CF6", "#EC4899", "#14B8A6", "#F97316"],
    "pastel": ["#93C5FD", "#FCD34D", "#86EFAC", "#FCA5A5", "#C4B5FD", "#F9A8D4", "#99F6E4", "#FDBA74"],
    "earth": ["#7C4A21", "#A3B18A", "#D4A373", "#588157", "#BC6C25", "#606C38", "#DDA15E", "#3A5A40"],
    "cool": ["#0B5FA5", "#14B8A6", "#6366F1", "#0EA5E9", "#22D3EE", "#64748B", "#818CF8", "#2DD4BF"],
    "warm": ["#C2410C", "#F59E0B", "#DC2626", "#EAB308", "#DB2777", "#F97316", "#B45309", "#E11D48"],
    "contrast": ["#111827", "#E11D48", "#2563EB", "#CA8A04", "#059669", "#7C3AED", "#EA580C", "#0891B2"],     # distinguishable in print and for colour-blind readers
    "gray": ["#111827", "#4B5563", "#9CA3AF", "#D1D5DB", "#374151", "#6B7280", "#E5E7EB", "#1F2937"],
}
PALETTE_NAMES = ("brand", "mono", *PALETTES)
LOOKS = ("clean", "minimal", "sharp", "bold")                   # charts: gridlines + rounded bars | no gridlines | square bars | thick lines
FLOW_LOOKS = ("rounded", "sharp", "pill", "outline")


def _mono(base: str) -> List[str]:
    """Eight steps of one colour, dark to light."""
    r, g, b = (int(base.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    out = []
    for t in (0.0, 0.18, 0.34, 0.5, 0.64, 0.76, 0.86, 0.93):
        out.append("#%02X%02X%02X" % tuple(round(c + (255 - c) * t) for c in (r, g, b)))
    return out


def palette(theme: Dict[str, str], custom: str = "") -> List[str]:
    custom = (custom or theme.get("_palette", "") or "").strip()
    if custom.lower() in PALETTES:
        return list(PALETTES[custom.lower()])
    if custom.lower() == "mono":
        return _mono(theme["primary"])
    if custom:
        got = [c.strip() for c in custom.split(",") if re.fullmatch(r"#[0-9a-fA-F]{6}", c.strip())]
        if got:
            return got
    return [theme["primary"], theme["accent"]] + EXTRA


def fmt(v: float, unit: str = "") -> str:
    a = abs(v)
    s = f"{v / 1e9:.3g}B" if a >= 1e9 else f"{v / 1e6:.3g}M" if a >= 1e6 else f"{v / 1e3:.3g}k" if a >= 1e4 else f"{v:.4g}"
    return (unit + s) if unit in ("$", "€", "£") else s + unit


def nice_ticks(lo: float, hi: float, n: int = 5) -> List[float]:
    if hi == lo:
        hi = lo + 1
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start = math.floor(lo / step) * step
    ticks, t = [], start
    while t <= hi + step * 0.999:
        ticks.append(round(t, 10))
        t += step
        if len(ticks) > 12:
            break
    return ticks


def _wrap(inner: str, w: int = W, h: int = H) -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" {FONT} font-size="11">{inner}</svg>'


def _legend(names: List[str], cols: List[str], y: float, x0: float = 56) -> str:
    out, x = [], x0
    for n, c in zip(names, cols, strict=False):
        out.append(f'<rect x="{x}" y="{y - 9}" width="11" height="11" rx="3" fill="{c}"/><text x="{x + 16}" y="{y}" fill="{INK}">{esc(n)}</text>')
        x += 30 + 6.3 * len(n)
    return "".join(out)


def _short(s: str, n: int = 14) -> str:
    return s if len(s) <= n else s[:n - 1] + "…"


def axis_chart(kind: str, names: List[str], cats: List[str], vals: List[List[float]], cols: List[str], unit: str = "", w: int = W, h: int = H, look: str = "clean") -> str:
    grid, rx, lw = look != "minimal", 0 if look == "sharp" else 3, 4.0 if look == "bold" else 2.5
    multi = len(vals) > 1
    stacked = kind == "stacked"
    horizontal = kind == "hbar"
    legend_h = 26 if multi else 0
    left = (min(120, 14 + 6.2 * max(len(_short(c, 18)) for c in cats)) if horizontal else 52)
    ml, mr, mt, mb = left, 18, 14, (30 if horizontal else 34) + legend_h
    pw, ph = w - ml - mr, h - mt - mb
    tot = [sum(s[i] for s in vals) for i in range(len(cats))]
    hi = max(max(tot) if stacked else max(max(s) for s in vals), 0)
    lo = min(0, min(min(s) for s in vals)) if not stacked else 0
    ticks = nice_ticks(lo, hi)
    lo, hi = ticks[0], ticks[-1]
    span = (hi - lo) or 1
    out: List[str] = []
    n, k = len(cats), len(vals)

    def sv(v: float) -> float:                                    # value -> pixel on the value axis
        return (mt + ph - (v - lo) / span * ph) if not horizontal else (ml + (v - lo) / span * pw)
    for t in ticks:
        p = sv(t)
        gl = GRID if grid else "none"                             # the minimal look keeps the numbers and drops the lines
        if horizontal:
            out.append(f'<line x1="{p:.1f}" y1="{mt}" x2="{p:.1f}" y2="{mt + ph}" stroke="{gl}"/><text x="{p:.1f}" y="{mt + ph + 15}" text-anchor="middle" fill="{MUTED}">{esc(fmt(t, unit))}</text>')
        else:
            out.append(f'<line x1="{ml}" y1="{p:.1f}" x2="{ml + pw}" y2="{p:.1f}" stroke="{gl}"/><text x="{ml - 8}" y="{p + 4:.1f}" text-anchor="end" fill="{MUTED}">{esc(fmt(t, unit))}</text>')
    slot = (ph if horizontal else pw) / n
    show_vals = n * (1 if stacked else k) <= 14
    if kind in ("bar", "stacked", "hbar"):
        bw = slot * 0.7 / (1 if stacked else k)
        for i, c in enumerate(cats):
            base = (mt + i * slot if horizontal else ml + i * slot) + slot * 0.15
            acc = 0.0
            for j, s in enumerate(vals):
                v = s[i]
                a, b = (acc, acc + v) if stacked else (0.0, v)
                off = 0 if stacked else j * bw
                p0, p1 = sv(a), sv(b)
                if horizontal:
                    x, y, w_, h_ = min(p0, p1), base + off, abs(p1 - p0), bw
                else:
                    x, y, w_, h_ = base + off, min(p0, p1), bw, abs(p1 - p0)
                out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(w_, 0):.1f}" height="{max(h_, 0):.1f}" rx="{rx}" fill="{cols[j % len(cols)]}"/>')
                if show_vals and not stacked:
                    tx, ty, anchor = (x + w_ + 4, y + h_ / 2 + 4, "start") if horizontal else (x + w_ / 2, y - 4, "middle")
                    out.append(f'<text x="{tx:.1f}" y="{ty:.1f}" text-anchor="{anchor}" fill="{INK}" font-size="10">{esc(fmt(v, unit))}</text>')
                acc = b
            lab = _short(c, 18 if horizontal else max(5, int(slot / 6.5)))
            if horizontal:
                out.append(f'<text x="{ml - 8}" y="{base + slot * 0.35 + 4:.1f}" text-anchor="end" fill="{INK}">{esc(lab)}</text>')
            else:
                out.append(f'<text x="{ml + i * slot + slot / 2:.1f}" y="{mt + ph + 16}" text-anchor="middle" fill="{INK}">{esc(lab)}</text>')
    else:                                                         # line / area
        for j, s in enumerate(vals):
            pts = [(ml + i * slot + slot / 2, sv(v)) for i, v in enumerate(s)]
            path = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
            if kind == "area":
                out.append(f'<polygon points="{pts[0][0]:.1f},{sv(max(lo, 0)):.1f} {path} {pts[-1][0]:.1f},{sv(max(lo, 0)):.1f}" fill="{cols[j % len(cols)]}" opacity="0.18"/>')
            out.append(f'<polyline points="{path}" fill="none" stroke="{cols[j % len(cols)]}" stroke-width="{lw}" stroke-linejoin="round" stroke-linecap="round"/>')
            for (x, y), v in zip(pts, s, strict=False):
                out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="#fff" stroke="{cols[j % len(cols)]}" stroke-width="2"/>')
                if show_vals and k == 1:
                    out.append(f'<text x="{x:.1f}" y="{y - 9:.1f}" text-anchor="middle" fill="{INK}" font-size="10">{esc(fmt(v, unit))}</text>')
        for i, c in enumerate(cats):
            out.append(f'<text x="{ml + i * slot + slot / 2:.1f}" y="{mt + ph + 16}" text-anchor="middle" fill="{INK}">{esc(_short(c, max(5, int(slot / 6.5))))}</text>')
    out.append(f'<line x1="{ml}" y1="{mt + ph}" x2="{ml + pw}" y2="{mt + ph}" stroke="#94a3b8"/>' if not horizontal else f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{mt + ph}" stroke="#94a3b8"/>')
    if multi:
        out.append(_legend(names, cols, h - 10, ml))
    return _wrap("".join(out), w, h)


def pie_chart(donut: bool, cats: List[str], values: List[float], cols: List[str], unit: str = "", w: int = W, h: int = H) -> str:
    vals = [max(v, 0.0) for v in values]
    total = sum(vals) or 1.0
    r = min(125.0, (h - 40) / 2, w * (0.2 if w < 500 else 0.27))
    cx, cy = r + 24, h / 2
    lx = cx + r + 34                                              # legend column
    out, ang = [], -math.pi / 2
    for i, v in enumerate(vals):
        if v <= 0:
            continue
        frac = v / total
        a2 = ang + frac * 2 * math.pi
        c = cols[i % len(cols)]
        if frac > 0.9999:
            out.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{c}"/>')
        else:
            x1, y1, x2, y2 = cx + r * math.cos(ang), cy + r * math.sin(ang), cx + r * math.cos(a2), cy + r * math.sin(a2)
            out.append(f'<path d="M{cx},{cy} L{x1:.1f},{y1:.1f} A{r},{r} 0 {1 if frac > 0.5 else 0} 1 {x2:.1f},{y2:.1f} Z" fill="{c}" stroke="#fff" stroke-width="2"/>')
        ang = a2
    if donut:
        out.append(f'<circle cx="{cx}" cy="{cy}" r="{r * 0.58:.1f}" fill="#fff"/><text x="{cx}" y="{cy + 2}" text-anchor="middle" font-size="22" font-weight="700" fill="{INK}">{esc(fmt(total, unit))}</text>'
                   f'<text x="{cx}" y="{cy + 20}" text-anchor="middle" fill="{MUTED}">total</text>')
    y = max(30, h / 2 - 14 * len(cats))
    room = max(6, int((w - lx - 100) / 6.3))
    for i, (c, v) in enumerate(zip(cats, vals, strict=False)):
        col = cols[i % len(cols)]
        out.append(f'<rect x="{lx:.0f}" y="{y - 10}" width="12" height="12" rx="3" fill="{col}"/><text x="{lx + 20:.0f}" y="{y}" fill="{INK}">{esc(_short(c, room))}</text>'
                   f'<text x="{w - 10}" y="{y}" text-anchor="end" fill="{MUTED}">{esc(fmt(v, unit))} · {v / total * 100:.0f}%</text>')
        y += 28
    return _wrap("".join(out), w, h)


def render_chart(kind: str, body: str, theme: Dict[str, str], unit: str = "", colors: str = "", header: Optional[bool] = None, narrow: bool = False, look: str = "") -> str:
    kind = kind.lower()
    look = (look or theme.get("_look", "") or "clean").lower()
    if look not in LOOKS:
        raise ValueError(f"unknown chart look {look!r}; use {', '.join(LOOKS)}")
    if kind not in CHARTS:
        raise ValueError(f"unknown chart type {kind!r}; use {', '.join(CHARTS)}")
    names, cats, vals = parse_data(body, header)
    cols = palette(theme, colors)
    w, h = (400, 300) if narrow else (W, H)                       # narrow: inside a column of a grid, so the text stays readable when scaled down
    if kind in ("pie", "donut"):
        return pie_chart(kind == "donut", cats, vals[0], cols, unit, w, h)
    return axis_chart(kind, names, cats, vals, cols, unit, w, h, look)


# ------------------------------------------------------------------ flow diagrams
def parse_flow(body: str) -> Tuple[Dict[str, str], List[Tuple[str, str, str]]]:
    """Lines like `A[Client] -> B[Gateway]: https -> C`. -> (id -> label, edges (a, b, edge label))."""
    labels: Dict[str, str] = {}
    edges: List[Tuple[str, str, str]] = []

    def node(tok: str) -> str:
        m = re.fullmatch(r"\s*([\w.\-]+)\s*(?:\[(.*?)\])?\s*", tok)
        if not m:
            m2 = re.fullmatch(r"\s*(.+?)\s*", tok)
            nid, lab = (m2.group(1) if m2 else tok.strip()), None
        else:
            nid, lab = m.group(1), m.group(2)
        labels.setdefault(nid, lab or nid)
        if lab:
            labels[nid] = lab
        return nid
    for ln in body.splitlines():
        ln = ln.strip()
        if not ln or "->" not in ln:
            if re.fullmatch(r"[\w.\-]+(?:\s*\[[^\]]*\])?", ln):                 # a lone node; markdown, table rows and prose are not nodes
                node(ln)
            continue
        parts = [p for p in ln.split("->")]
        prev = None
        for p in parts:
            label = ""
            if ":" in p and "[" not in p.split(":", 1)[1]:
                p, label = p.split(":", 1)
            cur = node(p)
            if prev is not None:
                edges.append((prev[0], cur, prev[1]))
            prev = (cur, label.strip())
    return labels, edges


FLOW_MAX_W = 760


def render_flow(body: str, theme: Dict[str, str], direction: str = "LR", look: str = "") -> str:
    look = (look or theme.get("_flow", "") or "rounded").lower()
    if look not in FLOW_LOOKS:
        raise ValueError(f"unknown flow look {look!r}; use {', '.join(FLOW_LOOKS)}")
    labels, edges = parse_flow(body)
    if not labels:
        raise ValueError("flow has no nodes; write lines like `Client -> API -> Database`")
    layer = {n: 0 for n in labels}
    for _ in range(len(labels)):                                  # longest path, bounded so a cycle cannot loop forever
        changed = False
        for a, b, _l in edges:
            if layer[b] < layer[a] + 1 and layer[a] + 1 < len(labels):
                layer[b], changed = layer[a] + 1, True
        if not changed:
            break
    cols: Dict[int, List[str]] = {}
    for n in labels:
        cols.setdefault(layer[n], []).append(n)
    lr = direction.upper() != "TB"
    size = {n: (max(110, 7.2 * len(labels[n]) + 30), 46) for n in labels}
    gap_main, gap_cross = 70, 26
    pos: Dict[str, Tuple[float, float]] = {}
    extent_cross = {li: sum((size[n][1] if lr else size[n][0]) + gap_cross for n in ns) - gap_cross for li, ns in cols.items()}      # keyed by layer: a cycle can leave gaps
    biggest = max(extent_cross.values())
    main = 20.0
    for li in sorted(cols):
        ns = cols[li]
        main_size = max((size[n][0] if lr else size[n][1]) for n in ns)
        cross = 20 + (biggest - extent_cross[li]) / 2
        for n in ns:
            w, h = size[n]
            x, y = (main, cross) if lr else (cross, main)
            pos[n] = (x + (main_size - w) / 2 if lr else x, y if lr else y + (main_size - h) / 2)
            cross += (h if lr else w) + gap_cross
        main += main_size + gap_main
    total_w = (main - gap_main + 20) if lr else (biggest + 40)
    total_h = (biggest + 40) if lr else (main - gap_main + 20)
    row_of = {n: 0 for n in labels}
    row_h = biggest + 44
    if lr and total_w > FLOW_MAX_W:                               # a long chain drawn in one line is scaled down until nobody can read it
        row, x = 0, 20.0
        for li in sorted(cols):
            wide = max(size[n][0] for n in cols[li])
            if x > 20 and x + wide + 20 > FLOW_MAX_W:
                row, x = row + 1, 20.0
            for n in cols[li]:
                row_of[n] = row
                pos[n] = (x + (wide - size[n][0]) / 2, pos[n][1] + row * row_h)
            x += wide + gap_main
        total_w = max(pos[n][0] + size[n][0] for n in labels) + 20
        total_h = biggest + 40 + row * row_h
    p, tint = theme["primary"], theme["tint"]
    out = [f'<defs><marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="{MUTED}"/></marker></defs>']
    for a, b, lab in edges:
        (ax, ay), (bx, by) = pos[a], pos[b]
        aw, ah = size[a]
        bw, bh = size[b]
        if lr and row_of[a] != row_of[b]:                          # from one row to the next: down, across the gap, into the box
            x1, y1, x2, y2 = ax + aw / 2, ay + ah, bx + bw / 2, by
            mid = 20 + row_of[a] * row_h + biggest + 22
            if row_of[b] < row_of[a]:
                y1, y2, mid = ay, by + bh, 20 + row_of[a] * row_h - 22
            d = f"M{x1:.1f},{y1:.1f} V{mid:.1f} H{x2:.1f} V{y2 - 2 if y2 > mid else y2 + 2:.1f}"
        elif lr:
            x1, y1, x2, y2 = ax + aw, ay + ah / 2, bx, by + bh / 2
            d = f"M{x1:.1f},{y1:.1f} C{(x1 + x2) / 2:.1f},{y1:.1f} {(x1 + x2) / 2:.1f},{y2:.1f} {x2 - 2:.1f},{y2:.1f}"
        else:
            x1, y1, x2, y2 = ax + aw / 2, ay + ah, bx + bw / 2, by
            d = f"M{x1:.1f},{y1:.1f} C{x1:.1f},{(y1 + y2) / 2:.1f} {x2:.1f},{(y1 + y2) / 2:.1f} {x2:.1f},{y2 - 2:.1f}"
        out.append(f'<path d="{d}" fill="none" stroke="{MUTED}" stroke-width="1.6" marker-end="url(#ar)"/>')
        if lab:
            out.append(f'<text x="{(x1 + x2) / 2:.1f}" y="{(y1 + y2) / 2 - 6:.1f}" text-anchor="middle" fill="{MUTED}" font-size="10">{esc(lab)}</text>')
    sources = {n for n in labels if layer[n] == 0}
    for n, (x, y) in pos.items():
        w, h = size[n]
        fill, ink = (p, "#fff") if n in sources else (tint, theme["dark"])
        rx, sw = {"sharp": (0, 1.5), "pill": (h / 2, 1.5), "outline": (8, 2.2)}.get(look, (10, 1.5))
        if look == "outline":                                      # white boxes with a coloured outline; the starting points get a heavier one
            fill, ink, sw = "#fff", theme["dark"], (2.8 if n in sources else 1.6)
        out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h}" rx="{rx}" fill="{fill}" stroke="{p}" stroke-width="{sw}"/>'
                   f'<text x="{x + w / 2:.1f}" y="{y + h / 2 + 4:.1f}" text-anchor="middle" font-weight="600" fill="{ink}">{esc(labels[n])}</text>')
    return _wrap("".join(out), int(total_w), int(total_h))


# ------------------------------------------------------------------ PNG for Word
def svg_to_png(svg: str, width_px: int = 1280) -> Optional[bytes]:
    try:
        import cairosvg
        return cairosvg.svg2png(bytestring=svg.encode(), output_width=width_px)
    except Exception:
        pass
    try:
        from playwright.sync_api import sync_playwright
        m = re.search(r'width="(\d+)" height="(\d+)"', svg)
        w, h = (int(m.group(1)), int(m.group(2))) if m else (W, H)

        def shoot() -> bytes:
            with sync_playwright() as pw:
                br = pw.chromium.launch(headless=True)
                try:
                    pg = br.new_page(viewport={"width": w, "height": h}, device_scale_factor=max(1, width_px / w))
                    pg.set_content(f'<body style="margin:0;background:#fff">{svg}</body>')
                    return pg.screenshot(clip={"x": 0, "y": 0, "width": w, "height": h})
                finally:
                    br.close()
        with ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(shoot).result(timeout=60)
    except Exception:
        return None
