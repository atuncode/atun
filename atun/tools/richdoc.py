"""Rich documents from extended Markdown: cover page, header/footer, contents, cards, callouts, frames, grids, KPI stats, icons, colour themes.

One parser, three renderers: HTML (self-contained, inline SVG icons), PDF (Chromium through Playwright: cover without header, running header
and page numbers on the body) and DOCX (python-docx: cover block, shaded cards, header, page-number footer). The syntax is plain Markdown plus:

    ---                                  front matter (all optional)
    title: Quarterly Report    subtitle: Platform health    author: Platform Team    date: 2026-11-25
    template: report|executive|proposal|memo|technical|paper|creative|runbook     a ready combination of the options below (docstyle.py)
    theme: ocean|forest|sunset|slate|violet|graphite|midnight|rose|emerald|corporate|mono    label: Technical report    toc: true    logo: assets/logo.png
    cover: gradient|band|split|minimal|centered|inline|none    cards: soft|outline|filled|flat|minimal    headings: underline|bar|plain|caps
    font: sans|serif|classic|modern    tables: striped|lines|grid    density: compact|normal|airy    palette: brand|mono|vivid|pastel|earth|cool|warm|contrast|gray
    header: text for the page header    footer: text for the page footer
    ---
    ::: card icon=rocket color=blue title="Fast"        a box with an icon and a title (inside a grid: side by side)
    Body text, **markdown** allowed.
    :::
    ::: grid cols=3 ... cards or stats ... :::          columns          ::: stat value="99.9%" label="Uptime" color=green icon=check :::
    ::: callout type=info|tip|warning|danger|success|note title="Heads up" ... :::
    ::: frame title="Architecture" ... :::              a bordered panel for diagrams, code, images
    ::: pagebreak :::
    ::: chart type=bar|stacked|hbar|line|area|pie|donut title="Revenue" unit="$"    rows `label, v1, v2` (optional header row)
    ::: flow dir=LR|TB    lines like `Client -> API: https -> Database`, `A[Label] -> B[Label]`
    charts, flows, tables and images can sit inside cards and frames
Icons: a name from ICONS (rocket, shield, chart, ...) or any emoji/character. Colours: blue green red amber purple teal gray primary."""
import base64
import html as htmllib
import io
import re
import shlex
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from atun.tools import charts, docstyle


class DocError(ValueError):
    """The document source is wrong (bad chart data, ...): reported to the model, never papered over by a fallback."""


# ------------------------------------------------------------------ design tokens
THEMES: Dict[str, Dict[str, str]] = {
    "ocean": {"primary": "#0B5FA5", "accent": "#14B8A6", "tint": "#EAF3FB", "dark": "#0F2A43"},
    "forest": {"primary": "#1F6F4A", "accent": "#D9A441", "tint": "#EAF5EE", "dark": "#12301F"},
    "sunset": {"primary": "#C2410C", "accent": "#F59E0B", "tint": "#FFF3E6", "dark": "#3B1D0E"},
    "slate": {"primary": "#334155", "accent": "#6366F1", "tint": "#F1F5F9", "dark": "#0F172A"},
    "violet": {"primary": "#6D28D9", "accent": "#EC4899", "tint": "#F3EEFD", "dark": "#2E1065"},
    "graphite": {"primary": "#374151", "accent": "#9CA3AF", "tint": "#F3F4F6", "dark": "#111827"},
    "midnight": {"primary": "#1E3A8A", "accent": "#F5B700", "tint": "#EEF2FF", "dark": "#0B1437"},
    "rose": {"primary": "#BE185D", "accent": "#FB7185", "tint": "#FDF2F8", "dark": "#4A0D2B"},
    "emerald": {"primary": "#047857", "accent": "#34D399", "tint": "#ECFDF5", "dark": "#022C22"},
    "corporate": {"primary": "#1D4ED8", "accent": "#0EA5E9", "tint": "#EFF6FF", "dark": "#172554"},
    "mono": {"primary": "#111827", "accent": "#6B7280", "tint": "#F3F4F6", "dark": "#000000"},
}
KNOWN_BLOCKS = {"card", "callout", "frame", "grid", "stat", "chart", "flow", "pagebreak"}
COLORS = {"blue": ("#2563EB", "#EAF1FE"), "green": ("#16A34A", "#E8F7EE"), "red": ("#DC2626", "#FDECEC"), "amber": ("#D97706", "#FEF3E2"),
          "purple": ("#7C3AED", "#F1EAFE"), "teal": ("#0D9488", "#E3F6F4"), "gray": ("#475569", "#F1F5F9")}
CALLOUTS = {"info": ("blue", "info"), "tip": ("green", "lightbulb"), "warning": ("amber", "alert"), "danger": ("red", "alert"),
            "success": ("green", "check"), "note": ("gray", "info")}
GLYPH = {"check": "✔", "alert": "⚠", "info": "ℹ", "lightbulb": "💡", "zap": "⚡", "star": "★", "heart": "♥", "rocket": "🚀", "shield": "🛡",
         "lock": "🔒", "globe": "🌐", "database": "🗄", "server": "🖥", "cloud": "☁", "code": "⌨", "chart": "📈", "clock": "⏱", "mail": "✉",
         "file": "📄", "search": "🔍", "settings": "⚙", "target": "◎", "flag": "⚑", "book": "📖", "link": "🔗", "dollar": "$", "users": "👥",
         "user": "👤", "cpu": "▣", "terminal": ">_", "trending": "↗", "x": "✖"}
_C = '<circle cx="12" cy="12" r="{r}"/>'
ICONS = {  # 24x24, stroke icons drawn for this project
    "check": '<path d="M20 6 9 17l-5-5"/>', "x": '<path d="M18 6 6 18M6 6l12 12"/>',
    "info": _C.format(r=10) + '<path d="M12 16v-4M12 8h.01"/>',
    "alert": '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0zM12 9v4M12 17h.01"/>',
    "lightbulb": '<path d="M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7c.6.5 1 1.3 1 2.3h6c0-1 .4-1.8 1-2.3A7 7 0 0 0 12 2z"/>',
    "zap": '<path d="M13 2 3 14h9l-1 8 10-12h-9z"/>', "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "lock": '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    "star": '<path d="m12 2 3.1 6.3 6.9 1-5 4.9 1.2 6.8L12 17.8 5.8 21l1.2-6.8-5-4.9 6.9-1z"/>',
    "heart": '<path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1.1L12 21l7.8-7.5 1-1.1a5.5 5.5 0 0 0 0-7.8z"/>',
    "rocket": '<path d="M12 2c3 2 5 6 5 10l-2 3H9l-2-3c0-4 2-8 5-10zM9 15l-2 5 5-2 5 2-2-5M12 8v.01"/>',
    "users": '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2M23 21v-2a4 4 0 0 0-3-3.9M16 3.1a4 4 0 0 1 0 7.8"/><circle cx="9" cy="7" r="4"/>',
    "user": '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
    "globe": _C.format(r=10) + '<path d="M2 12h20M12 2a15 15 0 0 1 0 20 15 15 0 0 1 0-20"/>',
    "database": '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.7-4 3-9 3s-9-1.3-9-3M3 5v14c0 1.7 4 3 9 3s9-1.3 9-3V5"/>',
    "server": '<rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><path d="M6 6h.01M6 18h.01"/>',
    "cloud": '<path d="M18 10h-1.3A8 8 0 1 0 9 20h9a5 5 0 0 0 0-10z"/>', "code": '<path d="m16 18 6-6-6-6M8 6l-6 6 6 6"/>',
    "chart": '<path d="M3 3v18h18M7 14l4-4 4 3 5-6"/>', "clock": _C.format(r=10) + '<path d="M12 6v6l4 2"/>',
    "mail": '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-10 6L2 7"/>',
    "file": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6M8 13h8M8 17h8"/>',
    "search": '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    "settings": '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>',
    "target": _C.format(r=10) + _C.format(r=6) + _C.format(r=2), "flag": '<path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1zM4 22v-7"/>',
    "book": '<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20V2H6.5A2.5 2.5 0 0 0 4 4.5v15zM20 17v5H6.5A2.5 2.5 0 0 1 4 19.5"/>',
    "link": '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>',
    "dollar": '<path d="M12 1v22M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/>',
    "cpu": '<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/>',
    "terminal": '<path d="m4 17 6-6-6-6M12 19h8"/>', "trending": '<path d="m22 7-8.5 8.5-5-5L2 17M16 7h6v6"/>',
}


ICON_ALIASES = {  # the names a model (or a person) naturally reaches for -> an icon that exists
    "tools": "settings", "tool": "settings", "wrench": "settings", "gear": "settings", "cog": "settings", "config": "settings", "brain": "cpu",
    "ai": "cpu", "llm": "cpu", "model": "cpu", "chip": "cpu", "security": "shield", "safe": "lock", "key": "lock", "api": "code", "dev": "code",
    "storage": "database", "db": "database", "data": "database", "network": "globe", "web": "globe", "internet": "globe", "cli": "terminal",
    "console": "terminal", "shell": "terminal", "bug": "alert", "warning": "alert", "error": "alert", "danger": "alert", "ok": "check",
    "success": "check", "done": "check", "performance": "zap", "speed": "zap", "fast": "zap", "power": "zap", "time": "clock", "timer": "clock",
    "docs": "book", "documentation": "book", "document": "file", "folder": "file", "files": "file", "person": "user", "team": "users",
    "people": "users", "money": "dollar", "cost": "dollar", "price": "dollar", "goal": "target", "aim": "target", "idea": "lightbulb",
    "tip": "lightbulb", "graph": "chart", "metrics": "chart", "analytics": "chart", "growth": "trending", "deploy": "rocket", "launch": "rocket",
    "email": "mail", "message": "mail", "find": "search", "lens": "search", "hosting": "server", "infra": "server", "compute": "cpu",
    "favorite": "heart", "like": "heart", "milestone": "flag", "roadmap": "flag", "reference": "link", "url": "link", "privacy": "lock",
}


def canon(name: object) -> str:
    n = str(name or "")
    return n if n in ICONS else ICON_ALIASES.get(n.lower(), n)


def svg_icon(name: str, color: str = "currentColor", size: int = 20) -> str:
    name = canon(name)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="{color}" '
            f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{ICONS[name]}</svg>')


# ------------------------------------------------------------------ parsing
class Node:
    def __init__(self, kind: str, attrs: Optional[dict] = None, text: str = ""):
        self.kind, self.attrs, self.text = kind, attrs or {}, text                  # kind: "md" or a directive name
        self.children: List["Node"] = []


class Doc:
    def __init__(self, meta: dict, body: List[Node]):
        self.meta, self.body = meta, body

    @property
    def style(self) -> Dict[str, str]:
        """Every look choice resolved: defaults < template < the document's own front matter (docstyle.resolve)."""
        return docstyle.resolve(self.meta, THEMES)

    @property
    def theme(self) -> Dict[str, str]:
        """The colours, plus the other choices the figure and docx renderers read (keys starting with _)."""
        st = self.style
        t = docstyle.brand(self.meta, THEMES.get(st["theme"], THEMES["ocean"]))
        t.update({"_palette": st["palette"], "_look": st["look"], "_flow": st["flow"], "_cards": st["cards"], "_tables": st["tables"], "_headings": st["headings"]})
        return t


def parse_front_matter(text: str) -> Tuple[dict, str]:
    m = re.match(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", text, re.S)
    if not m or not re.search(r"^[\w-]+\s*:", m.group(1), re.M):
        return {}, text
    meta: dict = {}
    for line in m.group(1).splitlines():
        k, sep, v = line.partition(":")
        if sep and re.fullmatch(r"[\w-]+", k.strip()):
            v = v.strip().strip("\"'")
            meta[k.strip().lower()] = {"true": True, "false": False}.get(v.lower(), v)
    return meta, text[m.end():]


def parse_attrs(rest: str) -> dict:
    out = {}
    try:
        parts = shlex.split(rest)
    except ValueError:
        parts = rest.split()
    for p in parts:
        k, sep, v = p.partition("=")
        out[k.lower()] = v if sep else True
    return out


def _outside_fences(body: str):
    fence = False
    for i, line in enumerate(body.split("\n")):
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        if not fence:
            yield i, line


def with_defaults(meta: dict, body: str) -> Tuple[dict, str]:
    """A designed document always has a front page: without a title in the front matter, the first `# Heading` becomes the title (and is
    taken out of the body, so it is not printed twice) and today's date is put on the cover. Documents with many sections get a contents list.
    `cover: false` and `toc: false` switch these off."""
    meta = dict(meta)
    lines = body.split("\n")
    if not meta.get("title") and docstyle.resolve(meta, THEMES)["cover"] != "none":
        for i, line in _outside_fences(body):
            m = re.match(r"#\s+(.+?)\s*#*\s*$", line)
            if m:
                meta["title"] = m.group(1)
                meta.setdefault("date", time.strftime("%Y-%m-%d"))
                del lines[i]
                break
            if line.strip() and not line.startswith(":::"):
                break                                                # the document does not open with a heading: no invented title
    if "toc" not in meta:
        heads = sum(1 for _i, line in _outside_fences("\n".join(lines)) if re.match(r"#{2,3}\s+\S", line))
        if heads >= 5:
            meta["toc"] = True
    return meta, "\n".join(lines)


COVER_TITLE = {"gradient": (40, 166), "band": (40, 138), "split": (34, 99), "minimal": (34, 166), "centered": (40, 150)}   # style -> (pt, usable mm)


def cover_title_size(title: str, style: str) -> int:
    """The cover title's size in points: the style's own, or smaller so that the longest word fits its column on one line."""
    base, width = COVER_TITLE.get(style, (40, 166))
    need = max((len(w) * (0.74 if w.isupper() else 0.62) for w in title.split()), default=0)   # width of the longest word, in ems
    return base if not need else max(18, min(base, int(width / (need * 0.3528))))


WORDS = {"es": ("Contenido", "Página"), "pt": ("Conteúdo", "Página"), "fr": ("Sommaire", "Page"), "de": ("Inhalt", "Seite"), "en": ("Contents", "Page")}
STOPWORDS = {"es": {"el", "los", "las", "del", "y", "una", "con", "por", "para", "es"}, "pt": {"o", "os", "do", "da", "em", "uma", "com", "não", "são", "é"},
             "fr": {"le", "les", "des", "et", "une", "est", "pour", "avec", "dans", "du"}, "de": {"der", "die", "und", "das", "ist", "mit", "für", "ein", "nicht", "den"},
             "en": {"the", "and", "of", "is", "to", "with", "for", "this", "are", "that"}}


def _all_text(nodes: list) -> str:
    return " ".join(n.text + " " + _all_text(n.children) for n in nodes)


def language(meta: dict, text: str) -> str:
    """The language of the words atun adds itself (contents, page number): `lang:` in the front matter, else what the text is written in."""
    said = str(meta.get("lang") or "").strip().lower()[:2]
    if said in WORDS:
        return said
    words = re.findall(r"[^\W\d_]+", text.lower())
    score = {k: sum(w in v for w in words) for k, v in STOPWORDS.items()}
    best = max(score, key=lambda k: score[k])
    return best if score[best] >= 3 and score[best] > score["en"] else "en"


def parse(text: str) -> Doc:
    meta, body = parse_front_matter(text.replace("\r\n", "\n"))
    meta, body = with_defaults(meta, body)
    root = Node("root")
    stack, fence = [root], False
    buf: List[str] = []

    def flush():
        if "".join(buf).strip():
            stack[-1].children.append(Node("md", text="\n".join(buf)))
        buf.clear()
    for line in body.split("\n"):
        if line.lstrip().startswith("```"):
            fence = not fence
        s = line.strip()
        if not fence and s.startswith(":::"):
            name, _, rest = s[3:].strip().partition(" ")
            flush()
            if name and name != "end":
                n = Node(name.lower(), parse_attrs(rest))
                stack[-1].children.append(n)
                if name.lower() != "pagebreak":
                    stack.append(n)
                continue
            if len(stack) > 1:
                stack.pop()
            continue
        buf.append(line)
    flush()
    return Doc(meta, root.children)


def figure_text(n: Node) -> str:
    return "\n".join(c.text for c in n.children if c.kind == "md")


def _flag(v: object) -> Optional[bool]:
    return True if str(v).lower() in ("true", "1", "yes") else False if str(v).lower() in ("false", "0", "no") else None


def figure_svg(n: Node, theme: Dict[str, str], narrow: bool = False) -> str:
    try:
        if n.kind == "flow":
            return charts.render_flow(figure_text(n), theme, str(n.attrs.get("dir", "LR")), str(n.attrs.get("look", "")))
        return charts.render_chart(str(n.attrs.get("type", "bar")), figure_text(n), theme, str(n.attrs.get("unit", "")), str(n.attrs.get("colors") or n.attrs.get("palette") or ""),
                                    _flag(n.attrs.get("header")) if "header" in n.attrs else None, narrow, str(n.attrs.get("look", "")))
    except ValueError as e:
        raise DocError(f"{n.kind}{' ' + repr(n.attrs['title']) if n.attrs.get('title') else ''}: {e}") from None


# ------------------------------------------------------------------ HTML
CSS = """
:root{--p:%(primary)s;--a:%(accent)s;--tint:%(tint)s;--dark:%(dark)s;--ink:#1f2937;--muted:#64748b;--line:#e5e7eb}
*{box-sizing:border-box}html{-webkit-print-color-adjust:exact;print-color-adjust:exact}
body{margin:0;font:11pt/1.6 "Segoe UI","Helvetica Neue",Arial,"Noto Sans",sans-serif;color:var(--ink);background:#fff}
.page{max-width:880px;margin:0 auto;padding:36px 40px}
.cover{background:linear-gradient(135deg,var(--dark),var(--p) 70%%,var(--a));color:#fff;min-height:297mm;display:flex;flex-direction:column;justify-content:center;padding:0 22mm;position:relative;break-after:page;overflow:hidden}
.cover .label{letter-spacing:.2em;text-transform:uppercase;font-size:10pt;opacity:.85;margin-bottom:18px;border-left:4px solid var(--a);padding-left:12px}
.cover h1{font-size:40pt;line-height:1.1;margin:0 0 14px;border:0;color:#fff;padding:0}
section.cover h1{text-transform:none;letter-spacing:normal;overflow-wrap:anywhere;border-left:0;padding-left:0}
.page .toc h2{border:0;padding:0}
.cover .sub{font-size:16pt;opacity:.9;max-width:520px}.cover .meta{position:absolute;left:22mm;bottom:22mm;font-size:11pt;opacity:.9}
.cover .meta b{display:block;font-size:13pt}.cover img.logo{position:absolute;right:22mm;top:20mm;max-height:60px;max-width:180px}
.cover:after{content:"";position:absolute;right:-60px;bottom:-60px;width:260px;height:260px;border-radius:50%%;background:rgba(255,255,255,.08)}
h1,h2,h3,h4{color:var(--dark);line-height:1.25;break-after:avoid}h1{font-size:22pt;border-bottom:3px solid var(--p);padding-bottom:6px;margin:34px 0 14px}
h2{font-size:16pt;margin:28px 0 10px;color:var(--p)}h3{font-size:13pt;margin:20px 0 8px}a{color:var(--p)}
.toc{background:var(--tint);border-radius:12px;padding:18px 24px;margin:8px 0 28px;break-inside:avoid}.toc h2{margin:0 0 8px;font-size:14pt}
.toc ol{margin:0;padding-left:0;list-style:none}.toc li{margin:3px 0}.toc li.l3{margin-left:18px;font-size:10pt;color:var(--muted)}.toc a{text-decoration:none}
table{border-collapse:collapse;width:100%%;margin:14px 0;font-size:10pt;break-inside:avoid}th{background:var(--p);color:#fff;text-align:left;padding:8px 10px}
td{padding:7px 10px;border-bottom:1px solid var(--line)}tr:nth-child(even) td{background:var(--tint)}
code{background:#f1f5f9;border-radius:4px;padding:1px 5px;font:9.5pt "JetBrains Mono",Consolas,monospace}
pre{background:#0f172a;color:#e2e8f0;border-radius:10px;padding:14px 16px;overflow:auto;break-inside:avoid;font-size:9pt}pre code{background:none;color:inherit;padding:0}
blockquote{margin:14px 0;padding:8px 16px;border-left:4px solid var(--a);background:var(--tint);border-radius:0 8px 8px 0;color:#334155}
img{max-width:100%%;height:auto;border-radius:8px}hr{border:0;border-top:1px solid var(--line);margin:24px 0}
.grid{display:grid;gap:14px;margin:16px 0;grid-template-columns:repeat(var(--cols,2),minmax(0,1fr))}
.card,.stat{background:#fff;border:1px solid var(--line);border-left:5px solid var(--c,var(--p));border-radius:12px;padding:14px 16px;break-inside:avoid;box-shadow:0 1px 4px rgba(15,23,42,.07)}
.card .ic,.callout .ic{width:36px;height:36px;border-radius:10px;background:var(--t,var(--tint));color:var(--c,var(--p));display:inline-flex;align-items:center;justify-content:center;font-size:17px;flex:none}
.card ul,.card ol,.callout ul,.callout ol{margin:6px 0;padding-left:20px}.frame img{max-height:150mm}
.card .hd{display:flex;gap:10px;align-items:center;margin-bottom:6px}.card .hd b{font-size:12pt;color:var(--dark)}.card p,.callout p{margin:6px 0}
.stat{text-align:left}.stat .v{white-space:nowrap;font-size:22pt;font-weight:700;color:var(--c,var(--p));line-height:1.1}.stat .l{color:var(--muted);font-size:10pt;margin-top:4px}
.stat .ic{position:absolute;top:10px;right:10px;color:var(--c,var(--p));opacity:.85}.stat{position:relative}
.callout{display:flex;gap:12px;background:var(--t);border:1px solid var(--c);border-left:5px solid var(--c);border-radius:10px;padding:12px 16px;margin:16px 0;break-inside:avoid}
.callout .ic{background:#fff}.callout b.t{display:block;color:var(--c);margin-bottom:2px}
.frame{border:1.5px solid var(--p);border-radius:12px;margin:16px 0;padding:12px 18px 8px;break-inside:avoid}
.frame>.ft{display:inline-block;margin-bottom:8px;background:var(--p);color:#fff;border-radius:999px;padding:1px 14px;font-size:9.5pt;font-weight:600}
.chart{margin:16px 0;break-inside:avoid;text-align:center}.chart svg{width:100%%;height:auto;max-width:640px}.chart .ct{font-weight:600;color:var(--dark);margin-bottom:4px;text-align:left}
.card table,.frame table{margin:8px 0;font-size:9.5pt}.card .chart,.frame .chart{margin:8px 0}.card svg{max-width:100%%}
.pagebreak{break-after:page}.part-cover .page,.part-cover .toc{display:none}.part-body .cover{display:none}
@media screen{.cover{min-height:70vh}.part-body .cover{display:none}}
@media print{.page{max-width:none;padding:0}.cover{min-height:296mm}}
"""

# One block per choice (see docstyle.py); the <body> carries one class per choice and the rules below pick the variant. Appended after CSS.
STYLE_CSS = """
body.ft-serif{font-family:Georgia,"Noto Serif","DejaVu Serif",serif}body.ft-classic{font-family:"Times New Roman",Times,"Liberation Serif",serif}
body.ft-modern{font-family:Inter,"SF Pro Text","Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
body.dn-compact{font-size:10pt;line-height:1.45}body.dn-compact .page{padding:26px 34px}body.dn-compact h1{margin-top:24px}body.dn-compact h2{margin-top:20px}
body.dn-airy{font-size:12pt;line-height:1.75}body.dn-airy .page{padding:44px 52px}
.hd-bar h1{border:0;border-left:7px solid var(--p);padding:2px 0 2px 14px}.hd-bar h2{border-left:4px solid var(--a);padding-left:10px}
.hd-plain h1{border:0;padding:0}.hd-plain h2{color:var(--dark)}
.hd-caps h1{border:0;padding:0;text-transform:uppercase;letter-spacing:.06em;font-size:18pt}
.hd-caps h2{text-transform:uppercase;letter-spacing:.12em;font-size:11pt;color:var(--p);border-bottom:1px solid var(--line);padding-bottom:4px}
.cd-outline .card,.cd-outline .stat{border:1.5px solid var(--c,var(--p));border-radius:6px;box-shadow:none}
.cd-outline .callout{background:#fff;border-width:1.5px;border-radius:6px}.cd-outline .frame{border-radius:6px}
.cd-filled .card,.cd-filled .stat{background:var(--t,var(--tint));border:0;border-radius:14px;box-shadow:none}.cd-filled .card .ic{background:#fff}
.cd-filled .callout{border:0;border-radius:14px}.cd-filled .frame{border-color:var(--line);background:var(--tint)}
.cd-flat .card,.cd-flat .stat{border:0;border-top:4px solid var(--c,var(--p));border-bottom:1px solid var(--line);border-radius:0;box-shadow:none;padding-top:12px}
.cd-flat .callout{border:0;border-top:4px solid var(--c);border-radius:0}.cd-flat .frame{border-radius:0}.cd-flat .frame>.ft{border-radius:0}
.cd-minimal .card,.cd-minimal .stat{border:0;border-bottom:1px solid var(--line);border-radius:0;box-shadow:none;background:none;padding:8px 2px}
.cd-minimal .card .ic{background:none;width:auto;height:auto}.cd-minimal .callout{background:none;border:0;border-left:3px solid var(--c);border-radius:0}
.cd-minimal .frame{border:0;border-top:1px solid var(--line);border-radius:0;padding-top:10px}.cd-minimal .frame>.ft{background:none;color:var(--muted);padding-left:0;border-radius:0}
.tb-lines th{background:none;color:var(--dark);border-bottom:2px solid var(--p)}.tb-lines tr:nth-child(even) td{background:none}
.tb-grid th{background:var(--tint);color:var(--dark);border:1px solid #cbd5e1}.tb-grid td{border:1px solid #cbd5e1}.tb-grid tr:nth-child(even) td{background:none}
.cover-band,.cover-split,.cover-minimal,.cover-centered{background:#fff;color:var(--ink)}
.cover-band:after,.cover-split:after,.cover-minimal:after,.cover-centered:after{display:none}
.cover-band h1,.cover-split h1,.cover-minimal h1,.cover-centered h1{color:var(--dark)}
.cover-band .sub,.cover-split .sub,.cover-minimal .sub,.cover-centered .sub{color:var(--muted);opacity:1}
.cover-band{border-left:30mm solid var(--p);padding-left:20mm}.cover-band:before{content:"";position:absolute;left:0;top:0;bottom:0;width:6mm;background:var(--a)}
.cover-band .meta{left:20mm}.cover-band .label{color:var(--p)}
.cover-split{padding-left:46%;padding-right:14mm}.cover-split:before{content:"";position:absolute;left:0;top:0;bottom:0;width:38%;background:linear-gradient(180deg,var(--p),var(--dark))}
.cover-split .meta{left:9mm;bottom:20mm;color:#fff;max-width:32%}.cover-split img.logo{left:9mm;right:auto;top:20mm;background:#fff;padding:6px;border-radius:6px}
.cover-split h1{font-size:34pt}.cover-split .label{color:var(--p)}
.cover-minimal h1{font-size:34pt;border-top:7px solid var(--p);padding-top:16px}.cover-minimal .label{border:0;padding:0;color:var(--muted)}
.cover-minimal .meta{border-top:1px solid var(--line);padding-top:10px;right:22mm;color:var(--muted)}.cover-minimal .meta b{color:var(--dark)}
.cover-centered{align-items:center;text-align:center}.cover-centered:before{content:"";position:absolute;inset:12mm;border:1.5px solid var(--p);pointer-events:none}
.cover-centered .label{border:0;padding:0;color:var(--p)}.cover-centered .meta{left:0;right:0;text-align:center;bottom:26mm}.cover-centered img.logo{right:50%;transform:translateX(50%)}
.titleblock{margin:0 0 24px;padding-bottom:14px;border-bottom:2px solid var(--p)}.titleblock .label{letter-spacing:.16em;text-transform:uppercase;font-size:9pt;color:var(--a);font-weight:700;margin-bottom:6px}
.titleblock h1{font-size:26pt;border:0;padding:0;margin:0 0 4px}.titleblock .sub{color:var(--muted);font-size:13pt}
.titleblock .meta{margin-top:10px;color:var(--muted);font-size:10pt;display:flex;gap:16px}.titleblock .meta b{color:var(--dark)}
.titleblock img.logo{float:right;max-height:44px;max-width:150px;border-radius:0}
"""

def _color(name: object, theme: Dict[str, str]) -> Tuple[str, str]:
    n = str(name or "primary").lower()
    if n in COLORS:
        return COLORS[n]
    if re.fullmatch(r"#[0-9a-fA-F]{6}", n):
        return n, "#F5F7FA"
    return theme["primary"], theme["tint"]


def _icon_html(name: object, color: str, size: int = 20) -> str:
    n = canon(name)
    if n in ICONS:
        return svg_icon(n, color, size)
    return htmllib.escape(n)


class HtmlBuilder:
    def __init__(self, doc: Doc, image: Optional[Callable[[str], Optional[str]]] = None):
        self.doc, self.theme = doc, doc.theme
        self.image: Callable[[str], Optional[str]] = image or (lambda src: None)
        self.headings: List[Tuple[int, str, str]] = []
        self._ids: Dict[str, int] = {}
        self._narrow = 0                                              # >0 while inside a grid with 2+ columns

    def _md(self, text: str) -> str:
        import markdown
        out = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists", "attr_list", "md_in_html"])
        out = re.sub(r"<h([1-3])>(.*?)</h\1>", self._heading, out, flags=re.S)
        return re.sub(r'(<img\b[^>]*?\bsrc=")([^"]+)(")', lambda m: m.group(1) + (self.image(m.group(2)) or m.group(2)) + m.group(3), out)

    def _heading(self, m: "re.Match") -> str:
        lvl, inner = int(m.group(1)), m.group(2)
        plain = htmllib.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
        slug = re.sub(r"[^\w]+", "-", plain.lower()).strip("-") or "section"
        n = self._ids[slug] = self._ids.get(slug, 0) + 1
        slug = slug if n == 1 else f"{slug}-{n}"
        if lvl in (2, 3):
            self.headings.append((lvl, plain, slug))
        return f'<h{lvl} id="{slug}">{inner}</h{lvl}>'

    def node(self, n: Node) -> str:
        t = self.theme
        if n.kind == "md":
            return self._md(n.text)
        if n.kind in ("chart", "flow"):
            ttl = f'<div class="ct">{htmllib.escape(str(n.attrs["title"]))}</div>' if n.attrs.get("title") else ""
            return f'<figure class="chart" style="margin-left:0;margin-right:0">{ttl}{figure_svg(n, t, self._narrow > 0)}</figure>'
        cols_n = str(n.attrs.get("cols", min(max(len(n.children), 1), 3)))
        narrow = n.kind == "grid" and cols_n.isdigit() and int(cols_n) >= 2
        self._narrow += narrow
        inner = "".join(self.node(c) for c in n.children)
        self._narrow -= narrow
        if n.kind == "pagebreak":
            return '<div class="pagebreak"></div>'
        if n.kind == "grid":
            cols = n.attrs.get("cols", min(max(len(n.children), 1), 3))
            return f'<div class="grid" style="--cols:{int(cols) if str(cols).isdigit() else 2}">{inner}</div>'
        if n.kind == "card":
            c, tint = _color(n.attrs.get("color"), t)
            ic = f'<span class="ic">{_icon_html(n.attrs.get("icon"), c)}</span>' if n.attrs.get("icon") else ""
            title = f'<b>{htmllib.escape(str(n.attrs.get("title", "")))}</b>' if n.attrs.get("title") else ""
            head = f'<div class="hd">{ic}{title}</div>' if ic or title else ""
            return f'<div class="card" style="--c:{c};--t:{tint}">{head}{inner}</div>'
        if n.kind == "stat":
            c, tint = _color(n.attrs.get("color"), t)
            ic = f'<span class="ic">{_icon_html(n.attrs.get("icon"), c, 24)}</span>' if n.attrs.get("icon") else ""
            return (f'<div class="stat" style="--c:{c};--t:{tint}">{ic}<div class="v">{htmllib.escape(str(n.attrs.get("value", "")))}</div>'
                    f'<div class="l">{htmllib.escape(str(n.attrs.get("label", "")))}</div></div>')
        if n.kind == "callout":
            kind = str(n.attrs.get("type", "info")).lower()
            cname, icon = CALLOUTS.get(kind, CALLOUTS["info"])
            c, tint = _color(n.attrs.get("color", cname), t)
            title = f'<b class="t">{htmllib.escape(str(n.attrs.get("title", "")))}</b>' if n.attrs.get("title") else ""
            return (f'<div class="callout" style="--c:{c};--t:{tint}"><span class="ic">{svg_icon(str(n.attrs.get("icon", icon)) if str(n.attrs.get("icon", icon)) in ICONS else icon, c)}</span>'
                    f'<div>{title}{inner}</div></div>')
        if n.kind == "frame":
            title = f'<span class="ft">{htmllib.escape(str(n.attrs.get("title", "")))}</span>' if n.attrs.get("title") else ""
            return f'<div class="frame">{title}{inner}</div>'
        return inner

    def cover(self) -> str:
        m = self.doc.meta
        style = self.doc.style["cover"]
        if not m.get("title") or style not in docstyle.PAGE_COVERS:
            return ""

        def e(k: str) -> str:
            return htmllib.escape(str(m.get(k, "")))
        logo = self.image(str(m["logo"])) if m.get("logo") else None
        parts = ['<section class="cover">' if style == "gradient" else f'<section class="cover cover-{style}">']
        if logo:
            bare = ' style="background:none;padding:0"' if m.get("logo_box") is False else ""
            parts.append(f'<img class="logo" src="{logo}"{bare}>')
        if m.get("label"):
            parts.append(f'<div class="label">{e("label")}</div>')
        size = cover_title_size(str(m["title"]), style)
        shrink = f' style="font-size:{size}pt"' if size < COVER_TITLE.get(style, (40, 166))[0] else ""
        parts.append(f'<h1{shrink}>{e("title")}</h1>')
        if m.get("subtitle"):
            parts.append(f'<div class="sub">{e("subtitle")}</div>')
        meta = "".join(f"<b>{e(k)}</b>" if k == "author" else f"<span>{e(k)}</span>" for k in ("author", "date") if m.get(k))
        parts.append(f'<div class="meta">{meta}</div></section>')
        return "".join(parts)

    def titleblock(self) -> str:
        """`cover: inline` (memo, runbook): the title, subtitle and who/when at the top of the first page, no page of its own."""
        m = self.doc.meta
        if not m.get("title") or self.doc.style["cover"] != "inline":
            return ""

        def e(k: str) -> str:
            return htmllib.escape(str(m.get(k, "")))
        logo = self.image(str(m["logo"])) if m.get("logo") else None
        meta = "".join(f"<b>{e(k)}</b>" if k == "author" else f"<span>{e(k)}</span>" for k in ("author", "date") if m.get(k))
        return ('<header class="titleblock">' + (f'<img class="logo" src="{logo}">' if logo else "") + (f'<div class="label">{e("label")}</div>' if m.get("label") else "")
                + f'<h1>{e("title")}</h1>' + (f'<div class="sub">{e("subtitle")}</div>' if m.get("subtitle") else "") + (f'<div class="meta">{meta}</div>' if meta else "") + "</header>")

    def lang(self) -> str:
        return language(self.doc.meta, " ".join(t for _l, t, _s in self.headings) + " " + _all_text(self.doc.body))

    def toc(self) -> str:
        if not self.doc.meta.get("toc") or not self.headings:
            return ""
        items = "".join(f'<li class="l{lvl}"><a href="#{slug}">{htmllib.escape(text)}</a></li>' for lvl, text, slug in self.headings)
        return f'<nav class="toc"><h2>{WORDS[self.lang()][0]}</h2><ol>{items}</ol></nav>'

    def build(self, part: str = "all") -> str:
        self.headings, self._ids = [], {}
        body = "".join(self.node(n) for n in self.doc.body)          # renders first so the headings are known for the contents
        title = htmllib.escape(str(self.doc.meta.get("title", "Document")))
        st = self.doc.style
        classes = f"part-{part} cd-{st['cards']} hd-{st['headings']} ft-{st['font']} tb-{st['tables']} dn-{st['density']}"
        return (f'<!doctype html><html><head><meta charset="utf-8"><title>{title}</title><style>{CSS % self.theme}{STYLE_CSS}</style></head>'
                f'<body class="{classes}">{self.cover()}<div class="page">{self.titleblock()}{self.toc()}{body}</div></body></html>')


IMAGE_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".svg": "image/svg+xml", ".webp": "image/webp"}
MAX_IMAGE = 15_000_000
Allow = Optional[Callable[[Path], bool]]


def resolve_image(src: str, base: Path, root: Path, allow: Allow = None) -> Tuple[Optional[Path], str]:
    """(file, '') when `src` is an image that may be embedded, else (None, why): 'remote', 'missing', 'outside' (it exists but is not in the
    project nor in a folder the user allowed), 'type' or 'large'. `src` may be relative to the document, to the project, or absolute."""
    if re.match(r"(?:[a-z][a-z0-9+.-]*:|//)", src):
        return None, "remote"
    seen_outside = False
    for folder in (base, root):
        f = (folder / src).resolve()
        if not f.is_file():
            continue
        inside = False
        try:
            f.relative_to(root.resolve())
            inside = True
        except ValueError:
            inside = bool(allow and allow(f))                       # a folder the user allowed (the session's jail rules), never a credentials folder
        if not inside:
            seen_outside = True
            continue
        if f.suffix.lower() not in IMAGE_MIME:
            return None, "type"
        if f.stat().st_size > MAX_IMAGE:
            return None, "large"
        return f, ""
    return None, "outside" if seen_outside else "missing"


def make_image_inliner(base: Path, root: Path, allow: Allow = None) -> Callable[[str], Optional[str]]:
    """src of a local image -> data URI (files in the project or in folders the user allowed; remote images are left alone)."""
    def inline(src: str) -> Optional[str]:
        f, _why = resolve_image(src, base, root, allow)
        if f is None:
            return None
        return f"data:{IMAGE_MIME[f.suffix.lower()]};base64,{base64.b64encode(f.read_bytes()).decode()}"
    return inline


def image_size(raw: bytes) -> Optional[Tuple[int, int]]:
    """(width, height) in pixels of a PNG, GIF or JPEG, read from its header; None when it cannot be told."""
    import struct
    try:
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", raw[16:24])
        if raw[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", raw[6:10])
        if raw[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(raw):
                if raw[i] != 0xFF:
                    i += 1
                    continue
                marker = raw[i + 1]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", raw[i + 5:i + 9])
                    return w, h
                i += 2 + struct.unpack(">H", raw[i + 2:i + 4])[0]
    except (struct.error, IndexError):
        pass
    return None


def _prepare(text: str, theme: str = "", template: str = "") -> Doc:
    """Parse, then apply what the caller asked for outside the document (the tool's theme= and template= arguments beat the front matter)."""
    doc = parse(text)
    if template:
        doc.meta["template"] = template
    if theme:
        doc.meta["theme"] = theme
    return doc


def to_html(text: str, base: Path, root: Path, theme: str = "", allow: Allow = None, template: str = "") -> str:
    doc = _prepare(text, theme, template)
    return HtmlBuilder(doc, make_image_inliner(base, root, allow)).build()


# ------------------------------------------------------------------ PDF (Chromium)
def _tpl(left: str, right: str) -> str:
    return (f'<div style="width:100%;font-size:8px;color:#64748b;padding:0 16mm;display:flex;justify-content:space-between;'
            f'-webkit-print-color-adjust:exact"><span>{htmllib.escape(left)}</span><span>{right}</span></div>')


def pdf_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return Path(pw.chromium.executable_path).exists()
    except Exception:
        return False


def to_pdf(text: str, out: Path, base: Path, root: Path, theme: str = "", allow: Allow = None, template: str = "") -> str:
    doc = _prepare(text, theme, template)
    b = HtmlBuilder(doc, make_image_inliner(base, root, allow))
    full = b.build("all")
    has_cover = bool(b.cover())
    head = str(doc.meta.get("header") or doc.meta.get("title") or "")
    foot = str(doc.meta.get("footer") or doc.meta.get("author") or "")
    page_no = WORDS[b.lang()][1] + ' <span class="pageNumber"></span> / <span class="totalPages"></span>'

    def run() -> int:
        from playwright.sync_api import sync_playwright
        parts: List[bytes] = []
        with sync_playwright() as pw:
            br = pw.chromium.launch(headless=True)
            try:
                ctx = br.new_context(java_script_enabled=False, service_workers="block")
                ctx.route("**/*", lambda r: r.continue_() if r.request.url.startswith(("data:", "about:")) else r.abort())     # no network from a document
                page = ctx.new_page()
                if has_cover:
                    page.set_content(b.build("cover"))
                    parts.append(page.pdf(prefer_css_page_size=False, width="210mm", height="297mm", print_background=True, margin={"top": "0", "bottom": "0", "left": "0", "right": "0"}))
                page.set_content(b.build("body") if has_cover else full)
                parts.append(page.pdf(format="A4", print_background=True, display_header_footer=True, header_template=_tpl(head, ""),
                                      footer_template=_tpl(foot, page_no), margin={"top": "22mm", "bottom": "18mm", "left": "16mm", "right": "16mm"}))
            finally:
                br.close()
        from pypdf import PdfReader, PdfWriter
        w = PdfWriter()
        for p in parts:
            for pg in PdfReader(io.BytesIO(p)).pages:
                w.add_page(pg)
        with open(out, "wb") as fh:
            w.write(fh)
        return len(w.pages)
    with ThreadPoolExecutor(max_workers=1) as ex:
        n = ex.submit(run).result(timeout=120)
    return f"designed pdf, {n} pages" + (" with cover" if has_cover else "")


# ------------------------------------------------------------------ DOCX
def _rgb(h: str):
    from docx.shared import RGBColor
    return RGBColor.from_string(h.lstrip("#").upper())


def _shade(cell, fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    pr = cell._tc.get_or_add_tcPr()
    for old in pr.findall(qn("w:shd")):
        pr.remove(old)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill.lstrip("#").upper())
    pr.append(shd)


def _borders(cell, **sides: Tuple[int, str]) -> None:
    """sides: left=(eighths of a point, 'RRGGBB'); unspecified sides get a hairline."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    pr = cell._tc.get_or_add_tcPr()
    b = OxmlElement("w:tcBorders")
    for side in ("top", "left", "bottom", "right"):
        sz, col = sides.get(side, (4, "E5E7EB"))
        e = OxmlElement(f"w:{side}")
        e.set(qn("w:val"), "single" if sz else "nil")
        e.set(qn("w:sz"), str(sz))
        e.set(qn("w:color"), col.lstrip("#").upper())
        b.append(e)
    pr.append(b)


def _pborder(owner, **sides: Tuple[int, str, int]) -> None:
    """A line beside a paragraph (or a paragraph style): top/left/bottom/right=(eighths of a point, 'RRGGBB', space in points)."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    ppr = owner.get_or_add_pPr()
    for old in ppr.findall(qn("w:pBdr")):
        ppr.remove(old)
    box = OxmlElement("w:pBdr")
    for side in ("top", "left", "bottom", "right"):
        if side in sides:
            sz, col, space = sides[side]
            e = OxmlElement(f"w:{side}")
            e.set(qn("w:val"), "single")
            e.set(qn("w:sz"), str(sz))
            e.set(qn("w:space"), str(space))
            e.set(qn("w:color"), col.lstrip("#").upper())
            box.append(e)
    ppr.insert_element_before(box, "w:shd", "w:tabs", "w:suppressAutoHyphens", "w:kinsoku", "w:wordWrap", "w:overflowPunct", "w:topLinePunct", "w:autoSpaceDE",
                              "w:autoSpaceDN", "w:bidi", "w:adjustRightInd", "w:snapToGrid", "w:spacing", "w:ind", "w:contextualSpacing", "w:mirrorIndents",
                              "w:suppressOverlap", "w:jc", "w:textDirection", "w:textAlignment", "w:textboxTightWrap", "w:outlineLvl", "w:divId", "w:cnfStyle",
                              "w:rPr", "w:sectPr", "w:pPrChange")


def _keep_together(table) -> None:
    """A one-row box (card, callout, frame, grid row) moves to the next page whole instead of splitting."""
    from docx.oxml import OxmlElement
    for row in table.rows:
        row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))


def _margins(cell, top=100, side=160) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    pr = cell._tc.get_or_add_tcPr()
    m = OxmlElement("w:tcMar")
    for k, v in (("top", top), ("left", side), ("bottom", top), ("right", side)):
        e = OxmlElement(f"w:{k}")
        e.set(qn("w:w"), str(v))
        e.set(qn("w:type"), "dxa")
        m.append(e)
    pr.append(m)


def _icon_run(par, name: str, color: str, size_pt: int = 14) -> None:
    """Icon as a PNG when cairosvg is there, else a coloured glyph."""
    from docx.shared import Pt
    name = canon(name)
    if name in ICONS:
        try:
            import cairosvg
            png = cairosvg.svg2png(bytestring=svg_icon(name, color, 48).encode(), output_width=96, output_height=96)
            par.add_run().add_picture(io.BytesIO(png), width=Pt(size_pt + 2))
            par.add_run("  ")
            return
        except Exception:
            pass
    glyph = GLYPH.get(name, name)
    if glyph:
        r = par.add_run(glyph + "  ")
        r.font.size, r.font.color.rgb = Pt(size_pt), _rgb(color)


class _Walk(HTMLParser):
    """Writes the HTML of a Markdown chunk into a docx container (document or table cell)."""

    def __init__(self, box, theme: Dict[str, str], ink: str = "1F2937", inline: Optional[Callable[[str], Optional[str]]] = None, width: float = 15.6):
        super().__init__(convert_charrefs=True)
        self.box, self.theme, self.ink = box, theme, ink
        self.inline, self.width = inline, width                      # images: resolver (src -> data URI) and the room the box has, in cm
        self.par: Any = None
        self.bold = self.ital = self.mono = 0
        self.href = ""
        self.lists: List[str] = []
        self.pre = False
        self.quote = 0
        self.style_next: Optional[str] = None
        self.in_table = 0
        self.rows: List[List[str]] = []
        self.cell: Optional[List[str]] = None
        self.th_row = False

    def _new(self, style: Optional[str] = None):
        from docx.shared import Pt
        try:
            self.par = self.box.add_paragraph(style=style)
        except KeyError:
            self.par = self.box.add_paragraph()
        self.par.paragraph_format.space_after = Pt(5)
        if self.quote:
            from docx.shared import Cm
            self.par.paragraph_format.left_indent = Cm(0.6)
        return self.par

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.in_table:
            if tag == "tr":
                self.rows.append([])
            elif tag in ("td", "th"):
                self.cell = []
                self.th_row = tag == "th"
            return
        if tag == "img":
            self._image(a.get("src", ""), a.get("alt", ""))
        elif tag == "table":
            self.in_table, self.rows = 1, []
        elif tag in ("h1", "h2", "h3", "h4"):
            self._new(f"Heading {tag[1]}")
        elif tag == "p":
            if not (self.lists and self.par is not None and self.style_next == "li"):
                self._new()
            self.style_next = None
        elif tag in ("ul", "ol"):
            self.lists.append(tag)
        elif tag == "li":
            self._new("List Number" if self.lists and self.lists[-1] == "ol" else "List Bullet")
            self.style_next = "li"
        elif tag == "pre":
            self.pre = True
            self._new()
        elif tag == "blockquote":
            self.quote += 1
        elif tag in ("strong", "b"):
            self.bold += 1
        elif tag in ("em", "i"):
            self.ital += 1
        elif tag == "code":
            self.mono += 1
        elif tag == "a":
            self.href = a.get("href", "")
        elif tag == "br" and self.par is not None:
            self.par.add_run().add_break()
        elif tag == "hr":
            self._new().add_run("―" * 30).font.color.rgb = _rgb("CBD5E1")

    def handle_endtag(self, tag):
        if self.in_table:
            if tag in ("td", "th") and self.cell is not None and self.rows:
                self.rows[-1].append(" ".join("".join(self.cell).split()))
                self.cell = None
            elif tag == "table":
                self.in_table = 0
                self._table()
            return
        if tag in ("ul", "ol") and self.lists:
            self.lists.pop()
        elif tag == "pre":
            self.pre = False
        elif tag == "blockquote":
            self.quote = max(0, self.quote - 1)
        elif tag in ("strong", "b"):
            self.bold = max(0, self.bold - 1)
        elif tag in ("em", "i"):
            self.ital = max(0, self.ital - 1)
        elif tag == "code":
            self.mono = max(0, self.mono - 1)
        elif tag == "a":
            self.href = ""

    def handle_data(self, data):
        from docx.shared import Pt
        if self.in_table:
            if self.cell is not None:
                self.cell.append(data)
            return
        if not self.pre and not data.strip():
            return
        if self.par is None:
            self._new()
        r = self.par.add_run(data if self.pre else re.sub(r"\s+", " ", data))
        r.bold, r.italic = bool(self.bold) or None, bool(self.ital) or None
        if self.mono or self.pre:
            r.font.name, r.font.size = "Consolas", Pt(9)
            r.font.color.rgb = _rgb("0F172A")
        elif self.href:
            r.font.color.rgb, r.underline = _rgb(self.theme["primary"]), True
        elif not self.par.style.name.startswith("Heading"):
            r.font.color.rgb = _rgb(self.ink)

    def _image(self, src: str, alt: str) -> None:
        """A picture exactly where it was written: scaled to the box (and to a page's height), centred, with its alt text as a caption.
        An SVG becomes a PNG first. An image that cannot be embedded leaves a visible note, never a silent gap."""
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.shared import Cm, Pt
        uri = self.inline(src) if self.inline else None
        raw = b""
        if uri and uri.startswith("data:"):
            head, _, payload = uri.partition(",")
            raw = base64.b64decode(payload)
            if "svg" in head:
                raw = charts.svg_to_png(raw.decode("utf-8", "replace")) or b""
        if not raw:
            self._new()
            run = self.par.add_run(f"[image not embedded: {src}]")
            run.italic, run.font.color.rgb, run.font.size = True, _rgb("B91C1C"), Pt(9)
            self.par = None
            return
        w_cm, h_cm = min(self.width, 15.6), None
        size = image_size(raw)
        if size and size[0] > 0:
            h_cm = w_cm * size[1] / size[0]
            if h_cm > 21.0:                                          # taller than a page can hold: shrink to fit, keeping the proportions
                w_cm, h_cm = 21.0 * size[0] / size[1], 21.0
        par = self._new()
        par.alignment = WD_ALIGN_PARAGRAPH.CENTER
        par.paragraph_format.keep_with_next = bool(alt)
        try:
            par.add_run().add_picture(io.BytesIO(raw), width=Cm(w_cm), height=Cm(h_cm) if h_cm else None)
        except Exception:
            self._new().add_run(f"[image not embedded: {src} (not a picture Word can read)]").italic = True
            self.par = None
            return
        if alt.strip():
            cap = self._new()
            cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
            r = cap.add_run(alt.strip())
            r.italic, r.font.size, r.font.color.rgb = True, Pt(9), _rgb("64748B")
        self.par = None

    def _table(self) -> None:
        from docx.shared import Pt
        rows = [r for r in self.rows if r]
        if not rows:
            return
        cols = max(len(r) for r in rows)
        t = self.box.add_table(rows=len(rows), cols=cols)
        look = self.theme.get("_tables", "striped")
        for i, r in enumerate(rows):
            for j in range(cols):
                c = t.cell(i, j)
                c.text = ""
                run = c.paragraphs[0].add_run(r[j] if j < len(r) else "")
                run.font.size = Pt(9.5)
                _margins(c, 60, 100)
                if look == "lines":                               # no fill: a heavy rule under the header, hairlines between rows
                    _borders(c, bottom=(12, self.theme["primary"]) if i == 0 else (4, "E5E7EB"), top=(0, "FFFFFF"), left=(0, "FFFFFF"), right=(0, "FFFFFF"))
                    if i == 0:
                        run.bold, run.font.color.rgb = True, _rgb(self.theme["dark"])
                elif look == "grid":                              # every cell boxed, a tinted header
                    _borders(c, bottom=(4, "CBD5E1"), top=(4, "CBD5E1"), left=(4, "CBD5E1"), right=(4, "CBD5E1"))
                    if i == 0:
                        _shade(c, self.theme["tint"])
                        run.bold, run.font.color.rgb = True, _rgb(self.theme["dark"])
                else:
                    _borders(c, bottom=(4, "E5E7EB"), top=(0, "FFFFFF"), left=(0, "FFFFFF"), right=(0, "FFFFFF"))
                    if i == 0:
                        _shade(c, self.theme["primary"])
                        run.bold, run.font.color.rgb = True, _rgb("FFFFFF")
                    elif i % 2 == 0:
                        _shade(c, self.theme["tint"])
        self.box.add_paragraph().paragraph_format.space_after = Pt(2)
        self.par = None


def _md_into(box, text: str, theme: Dict[str, str], inline: Callable[[str], Optional[str]], width: float = 15.6) -> None:
    import markdown
    h = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
    _Walk(box, theme, inline=inline, width=width).feed(h)


def _figure(box, n: Node, theme: Dict[str, str], width: float) -> None:
    """A chart or flow diagram: title, then a PNG of the SVG; without a rasteriser, the data as a table."""
    from docx.shared import Cm, Pt
    svg = figure_svg(n, theme, width < 10)
    if n.attrs.get("title"):
        p = box.add_paragraph()
        p.paragraph_format.keep_with_next, p.paragraph_format.space_after = True, Pt(2)
        r = p.add_run(str(n.attrs["title"]))
        r.bold, r.font.size, r.font.color.rgb = True, Pt(10.5), _rgb(theme["dark"])
    png = charts.svg_to_png(svg)
    if png:
        box.add_paragraph().add_run().add_picture(io.BytesIO(png), width=Cm(min(width, 15.6)))
        return
    if n.kind == "flow":
        labels, edges = charts.parse_flow(figure_text(n))
        box.add_paragraph(" ; ".join(f"{labels[a]} → {labels[b]}" for a, b, _l in edges) or ", ".join(labels.values()))
        return
    names, cats, vals = charts.parse_data(figure_text(n))
    t = box.add_table(rows=len(cats) + 1, cols=len(vals) + 1)
    for j, head in enumerate([""] + names):
        c = t.cell(0, j)
        c.text = ""
        r = c.paragraphs[0].add_run(head)
        r.bold, r.font.color.rgb = True, _rgb("FFFFFF")
        _shade(c, theme["primary"])
    for i, cat in enumerate(cats):
        t.cell(i + 1, 0).text = cat
        for j, s in enumerate(vals):
            t.cell(i + 1, j + 1).text = charts.fmt(s[i])
    box.add_paragraph()


def _cell_clear(cell) -> None:
    for p in list(cell.paragraphs)[1:]:
        p._element.getparent().remove(p._element)


def _card_cell(cell, n: Node, theme: Dict[str, str], inline, width: float = 15.0) -> None:
    from docx.shared import Pt
    c, tint = _color(n.attrs.get("color"), theme)
    if n.kind == "callout":
        cname, icon = CALLOUTS.get(str(n.attrs.get("type", "info")).lower(), CALLOUTS["info"])
        c, tint = _color(n.attrs.get("color", cname), theme)
    cards, light = theme.get("_cards", "soft"), "E5E7EB"
    if cards == "outline":
        _shade(cell, "#FFFFFF")
        _borders(cell, left=(12, c), top=(12, c), bottom=(12, c), right=(12, c))
    elif cards == "filled":
        _shade(cell, tint)
        _borders(cell, left=(0, tint), top=(0, tint), bottom=(0, tint), right=(0, tint))
    elif cards == "flat":
        _shade(cell, "#FFFFFF")
        _borders(cell, top=(24, c), bottom=(4, light), left=(0, "FFFFFF"), right=(0, "FFFFFF"))
    elif cards == "minimal":
        _shade(cell, "#FFFFFF")
        _borders(cell, bottom=(4, light), top=(0, "FFFFFF"), left=(18, c) if n.kind == "callout" else (0, "FFFFFF"), right=(0, "FFFFFF"))
    else:                                                     # soft: the original look
        _shade(cell, tint if n.kind in ("callout", "stat") else "#FFFFFF" if n.kind == "card" else tint)
        _borders(cell, left=(36, c), top=(4, light), bottom=(4, light), right=(4, light))
    _margins(cell)
    first = cell.paragraphs[0]
    first.paragraph_format.space_after = Pt(3)
    if n.kind == "stat":
        r = first.add_run(str(n.attrs.get("value", "")))
        r.bold, r.font.size, r.font.color.rgb = True, Pt(24), _rgb(c)
        p2 = cell.add_paragraph()
        r2 = p2.add_run(str(n.attrs.get("label", "")))
        r2.font.size, r2.font.color.rgb = Pt(10), _rgb("64748B")
        return
    icon_name = str(n.attrs.get("icon", icon if n.kind == "callout" else ""))
    if icon_name:
        _icon_run(first, icon_name, c)
    if n.attrs.get("title"):
        r = first.add_run(str(n.attrs["title"]))
        r.bold, r.font.size, r.font.color.rgb = True, Pt(12), _rgb(c if n.kind == "callout" else theme["dark"])
    for ch in n.children:
        _emit(cell, ch, theme, inline, width - 0.8)
    if not (icon_name or n.attrs.get("title")) and len(cell.paragraphs) > 1:
        first._element.getparent().remove(first._element)


def _emit(box, n: Node, theme: Dict[str, str], inline, width: float = 15.6) -> None:
    from docx.enum.text import WD_BREAK
    from docx.shared import Pt
    if n.kind == "md":
        _md_into(box, n.text, theme, inline, width)
    elif n.kind == "pagebreak":
        box.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    elif n.kind in ("chart", "flow"):
        _figure(box, n, theme, width)
    elif n.kind == "grid":
        items = [c for c in n.children if c.kind != "md"] or n.children
        cols = n.attrs.get("cols", min(max(len(items), 1), 3))
        cols = int(cols) if str(cols).isdigit() and int(cols) > 0 else 2
        rows = -(-len(items) // cols)
        t = box.add_table(rows=rows, cols=cols)
        _keep_together(t)
        for i, item in enumerate(items):
            cell = t.cell(i // cols, i % cols)
            cw = 15.6 / cols - 0.5
            if item.kind in ("card", "stat", "callout"):
                _card_cell(cell, item, theme, inline, cw)
            else:
                _emit(cell, item, theme, inline, cw)
        box.add_paragraph().paragraph_format.space_after = Pt(4)
    elif n.kind in ("card", "callout", "stat"):
        t = box.add_table(rows=1, cols=1)
        _keep_together(t)
        _card_cell(t.cell(0, 0), n, theme, inline)
        box.add_paragraph().paragraph_format.space_after = Pt(4)
    elif n.kind == "frame":
        t = box.add_table(rows=1, cols=1)
        _keep_together(t)
        cell = t.cell(0, 0)
        _borders(cell, top=(12, theme["primary"]), bottom=(12, theme["primary"]), left=(12, theme["primary"]), right=(12, theme["primary"]))
        _margins(cell, 120, 180)
        if n.attrs.get("title"):
            r = cell.paragraphs[0].add_run(str(n.attrs["title"]).upper())
            r.bold, r.font.size, r.font.color.rgb = True, Pt(9), _rgb(theme["primary"])
        for ch in n.children:
            _emit(cell, ch, theme, inline, 14.4)
        box.add_paragraph().paragraph_format.space_after = Pt(4)
    else:
        for ch in n.children:
            _emit(box, ch, theme, inline, width)


def _line(cell_or_doc, text: str, size: float, color: str, bold: bool = False, before: float = 0, after: float = 0, align=None, caps: bool = False):
    """One paragraph of a cover: first paragraph of a cell is reused when it is still empty."""
    from docx.shared import Pt
    box = cell_or_doc
    p = box.paragraphs[0] if hasattr(box, "paragraphs") and box.paragraphs and not box.paragraphs[0].text and not box.paragraphs[0].runs and getattr(box, "_cover_first", True) else box.add_paragraph()
    if hasattr(box, "_tc"):
        box._cover_first = False
    r = p.add_run(text.upper() if caps else text)
    r.bold, r.font.size, r.font.color.rgb = bold, Pt(size), _rgb(color)
    p.paragraph_format.space_before, p.paragraph_format.space_after = Pt(before), Pt(after)
    if align is not None:
        p.alignment = align
    return p


def _box_row(d, widths_cm, fill=None):
    """A one-row table as tall as a page; each cell gets the given width."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm
    t = d.add_table(rows=1, cols=len(widths_cm))
    t.autofit = False
    for i, w in enumerate(widths_cm):
        t.columns[i].width = Cm(w)
        t.cell(0, i).width = Cm(w)
    tr = t.rows[0]._tr.get_or_add_trPr()
    h = OxmlElement("w:trHeight")
    h.set(qn("w:val"), str(int(20.5 * 567)))
    h.set(qn("w:hRule"), "atLeast")
    tr.append(h)
    return t


def _docx_cover(d, meta: dict, th: Dict[str, str], kind: str) -> bool:
    """The front page in the chosen style. True when it is a page of its own (the caller then breaks the page and gives the body its own header)."""
    from docx.enum.table import WD_ALIGN_VERTICAL
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    dark, prim, acc = th["dark"], th["primary"], th["accent"]
    label, sub = str(meta.get("label") or ""), str(meta.get("subtitle") or "")
    author, date = str(meta.get("author") or ""), str(meta.get("date") or "")
    title = str(meta["title"])
    white = "FFFFFF"

    def plain(cell, fill):
        _shade(cell, fill)
        _borders(cell, left=(0, white), right=(0, white), top=(0, white), bottom=(0, white))

    if kind == "gradient":
        t = _box_row(d, [16.6])
        c = t.cell(0, 0)
        plain(c, dark)
        _margins(c, 700, 500)
        if label:
            _line(c, label + "\n\n", 10, acc, True, caps=True)
        _line(c, title, 34, white, True)
        if sub:
            _line(c, sub, 15, "DCE7F2")
        for text, bold in ((author, True), (date, False)):
            if text:
                _line(c, text, 12, white, bold, before=60 if bold else 0)
    elif kind == "band":
        t = _box_row(d, [1.8, 14.8])
        plain(t.cell(0, 0), prim)
        c = t.cell(0, 1)
        plain(c, white)
        _margins(c, 900, 500)
        c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        if label:
            _line(c, label, 10, prim, True, after=14, caps=True)
        _line(c, title, 34, dark, True, after=8)
        if sub:
            _line(c, sub, 15, "64748B", after=40)
        for text, bold in ((author, True), (date, False)):
            if text:
                _line(c, text, 12, dark if bold else "64748B", bold, before=70 if bold else 0)
    elif kind == "split":
        t = _box_row(d, [6.0, 10.6])
        left, right = t.cell(0, 0), t.cell(0, 1)
        plain(left, prim)
        plain(right, white)
        _margins(left, 600, 360)
        _margins(right, 900, 440)
        left.vertical_alignment, right.vertical_alignment = WD_ALIGN_VERTICAL.BOTTOM, WD_ALIGN_VERTICAL.CENTER
        if label:
            _line(left, label, 9.5, white, True, after=18, caps=True)
        for text, bold in ((author, True), (date, False)):
            if text:
                _line(left, text, 11, white, bold)
        _line(right, title, 32, dark, True, after=10)
        if sub:
            _line(right, sub, 14, "64748B")
    elif kind == "minimal":
        if label:
            _line(d, label, 10, "64748B", True, before=150, after=10, caps=True)
        p = _line(d, title, 32, dark, True, before=0 if label else 150, after=6)
        _pborder(p._p, top=(48, prim, 14))
        if sub:
            _line(d, sub, 15, "64748B", after=10)
        for text, bold in ((author, True), (date, False)):
            if text:
                p = _line(d, text, 12, dark if bold else "64748B", bold, before=190 if bold else 0)
                if bold:
                    _pborder(p._p, top=(4, "CBD5E1", 8))
    elif kind == "centered":
        t = _box_row(d, [16.6])
        c = t.cell(0, 0)
        _shade(c, white)
        _borders(c, left=(12, prim), right=(12, prim), top=(12, prim), bottom=(12, prim))
        _margins(c, 900, 600)
        c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        mid = WD_ALIGN_PARAGRAPH.CENTER
        if label:
            _line(c, label, 10, prim, True, after=16, align=mid, caps=True)
        _line(c, title, 32, dark, True, after=10, align=mid)
        if sub:
            _line(c, sub, 14, "64748B", after=50, align=mid)
        for text, bold in ((author, True), (date, False)):
            if text:
                _line(c, text, 12, dark if bold else "64748B", bold, before=60 if bold else 0, align=mid)
    else:                                                     # inline: a title block at the top of the first page
        if label:
            _line(d, label, 9, acc, True, after=4, caps=True)
        _line(d, title, 26, dark, True, after=2)
        if sub:
            _line(d, sub, 13, "64748B", after=4)
        byline = "   ·   ".join(x for x in (author, date) if x)
        p = _line(d, byline, 10, "64748B", after=14) if byline else d.add_paragraph()
        _pborder(p._p, bottom=(16, prim, 8))
        return False
    d.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    return True


def to_docx(text: str, out: Path, base: Path, root: Path, theme: str = "", allow: Allow = None, template: str = "") -> str:
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt
    doc = _prepare(text, theme, template)
    th, meta, style = doc.theme, doc.meta, doc.style
    inline = make_image_inliner(base, root, allow)
    d = Document()
    sec = d.sections[0]
    sec.page_width, sec.page_height = Cm(21), Cm(29.7)
    sec.left_margin = sec.right_margin = Cm(2.2)                  # the covers are 16.6 cm wide: the page text area
    sec.top_margin, sec.bottom_margin = Cm(2.4), Cm(2.2)
    st = d.styles
    face = docstyle.FONTS[style["font"]][1]
    body_pt = {"compact": 10, "normal": 11, "airy": 12}[style["density"]]
    st["Normal"].font.name, st["Normal"].font.size = face, Pt(body_pt)
    for lvl, size in ((1, 20), (2, 15), (3, 12.5), (4, 11)):
        s = st[f"Heading {lvl}"]
        s.font.name, s.font.size, s.font.bold = face, Pt(size), True
        s.font.color.rgb = _rgb(th["dark"] if lvl == 1 else th["primary"])
        s.paragraph_format.space_before, s.paragraph_format.space_after = Pt(16 if lvl > 1 else 22), Pt(6)
    h1, h2 = st["Heading 1"], st["Heading 2"]
    if style["headings"] == "underline":
        _pborder(h1.element, bottom=(18, th["primary"], 4))
    elif style["headings"] == "bar":
        _pborder(h1.element, left=(48, th["primary"], 8))
        _pborder(h2.element, left=(32, th["accent"], 6))
        h1.paragraph_format.left_indent = h2.paragraph_format.left_indent = Cm(0.35)
    elif style["headings"] == "caps":
        h1.font.all_caps = h2.font.all_caps = True
        h1.font.size, h2.font.size = Pt(17), Pt(11)
        _pborder(h2.element, bottom=(4, "CBD5E1", 3))
    has_cover = False
    if meta.get("title") and style["cover"] != "none":
        has_cover = _docx_cover(d, meta, th, style["cover"])
        if has_cover:
            sec.different_first_page_header_footer = True
    hp = sec.header.paragraphs[0]
    r = hp.add_run(str(meta.get("header") or meta.get("title") or ""))
    r.font.size, r.font.color.rgb = Pt(8.5), _rgb("64748B")
    fp = sec.footer.paragraphs[0]
    r = fp.add_run(str(meta.get("footer") or meta.get("author") or "") + "    Page ")
    r.font.size, r.font.color.rgb = Pt(8.5), _rgb("64748B")
    run = fp.add_run()
    for kind, txt in (("begin", None), (None, "PAGE"), ("end", None)):
        el = OxmlElement("w:fldChar" if kind else "w:instrText")
        if kind:
            el.set(qn("w:fldCharType"), kind)
        else:
            el.text = txt
            el.set(qn("xml:space"), "preserve")
        run._r.append(el)
    run.font.size = Pt(8.5)
    if meta.get("toc"):
        b = HtmlBuilder(doc)
        b.build()
        if b.headings:
            d.add_paragraph(WORDS[language(meta, _all_text(doc.body))][0], style="Heading 1")
            for lvl, txt, _s in b.headings:
                p = d.add_paragraph()
                p.paragraph_format.left_indent = Cm(0.8 * (lvl - 2))
                p.paragraph_format.space_after = Pt(2)
                p.add_run(txt).font.color.rgb = _rgb(th["primary"] if lvl == 2 else "64748B")
    for n in doc.body:
        _emit(d, n, th, inline)
    d.save(str(out))
    return "designed docx" + (" with cover" if has_cover else "")


def flatten_directives(text: str) -> str:
    """The same document without the ::: layout blocks: titles become bold lines, chart and flow data become code blocks. Used to retry when
    the designed layout fails on something odd, so the user still gets the content."""
    meta_end = 0
    m = re.match(r"\A---[ \t]*\n.*?\n---[ \t]*(?:\n|\Z)", text, re.S)
    if m:
        meta_end = m.end()
    out: List[str] = []
    stack: List[str] = []
    fence = False
    for line in text[meta_end:].replace("\r\n", "\n").split("\n"):
        if line.lstrip().startswith("```"):
            fence = not fence
        s = line.strip()
        if not fence and s.startswith(":::"):
            name, _, rest = s[3:].strip().partition(" ")
            name = name.lower()
            if name and name != "end":
                attrs = parse_attrs(rest)
                if name != "pagebreak":
                    stack.append(name)
                if name in ("chart", "flow"):
                    out.append("```")
                elif attrs.get("title"):
                    out.append(f"**{attrs['title']}**\n")
                elif name == "stat":
                    out.append(f"**{attrs.get('value', '')}** {attrs.get('label', '')}\n")
            elif stack and stack.pop() in ("chart", "flow"):
                out.append("```")
            continue
        out.append(line)
    return text[:meta_end] + "\n".join(out)


def lint(text: str, base: Path, root: Path, allow: Allow = None) -> List[str]:
    """Mistakes in the markup that the engine would otherwise accept silently: unknown icons and colours, images that are not there, blocks
    that were never closed, a stray closing line. Returned as short messages for the model to act on."""
    out: List[str] = []
    meta, body = parse_front_matter(text.replace("\r\n", "\n"))
    out += [p + " (ignored)" for p in docstyle.problems(meta, THEMES)]
    stack: List[Tuple[str, str]] = []
    fence = False
    unknown_icons: List[str] = []
    bad_colors: List[str] = []
    missing: List[str] = []
    outside: List[str] = []
    for line in body.split("\n"):
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        s = line.strip()
        if fence:
            continue
        if s.startswith(":::"):
            name, _, rest = s[3:].strip().partition(" ")
            name = name.lower()
            if name and name != "end":
                attrs = parse_attrs(rest)
                if name not in KNOWN_BLOCKS:
                    out.append(f"unknown block '::: {name}' (use: {', '.join(sorted(KNOWN_BLOCKS))})")
                if name != "pagebreak":
                    stack.append((name, str(attrs.get("title", ""))))
                if name == "chart":
                    pal = str(attrs.get("palette", ""))
                    if pal and pal.lower() not in charts.PALETTE_NAMES and not re.fullmatch(r"#[0-9a-fA-F]{6}(,\s*#[0-9a-fA-F]{6})*", pal):
                        out.append(f"unknown chart palette {pal!r}: use {', '.join(charts.PALETTE_NAMES)}")
                    if attrs.get("look") and str(attrs["look"]).lower() not in charts.LOOKS:
                        out.append(f"unknown chart look {attrs['look']!r}: use {', '.join(charts.LOOKS)}")
                if name == "flow" and attrs.get("look") and str(attrs["look"]).lower() not in charts.FLOW_LOOKS:
                    out.append(f"unknown flow look {attrs['look']!r}: use {', '.join(charts.FLOW_LOOKS)}")
                icon = str(attrs.get("icon", ""))
                if icon and icon.isascii() and icon.isalpha() and canon(icon) not in ICONS:
                    unknown_icons.append(icon)
                color = str(attrs.get("color", ""))
                if color and color not in COLORS and color != "primary" and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                    bad_colors.append(color)
            elif stack:
                stack.pop()
            else:
                out.append("a stray ':::' line closes nothing")
            continue
        for m in re.finditer(r"!\[[^\]]*\]\(([^)\s]+)", s):
            _f, why = resolve_image(m.group(1), base, root, allow)
            (outside if why == "outside" else missing if why in ("missing", "type", "large") else []).append(m.group(1))
    if meta.get("logo"):
        _f, why = resolve_image(str(meta["logo"]), base, root, allow)
        (outside if why == "outside" else missing if why in ("missing", "type", "large") else []).append(str(meta["logo"]))
    if stack:
        first = stack[0]
        out.append(f"{len(stack)} block(s) never closed with a ':::' line (the first is '{first[0]}'{' ' + repr(first[1]) if first[1] else ''}): "
                   f"everything after it ended up inside it")
    if unknown_icons:
        out.append(f"unknown icon name(s) {sorted(set(unknown_icons))} are drawn as plain text; use one of: {', '.join(sorted(ICONS))} (or an emoji)")
    if bad_colors:
        out.append(f"unknown colour(s) {sorted(set(bad_colors))}; use blue green red amber purple teal gray or #RRGGBB")
    if missing:
        out.append(f"image file(s) not found (or not a png/jpg/gif/svg, or over 15 MB), so NOT embedded: {sorted(set(missing))}; create them first "
                   f"(the diagram tool draws PNGs) or fix the path")
    if outside:
        out.append(f"image file(s) {sorted(set(outside))} exist but are OUTSIDE the project and the folders you allowed, so they are NOT embedded: copy them into "
                   f"the project (run_shell: cp <file> ./docs/) and use that relative path, or ask the user to allow the folder (/allow <dir>)")
    return out


# ------------------------------------------------------------------ entry point
def rich_available() -> Optional[str]:
    """None when the rich engine can run, else the missing library."""
    for mod, pkg in (("markdown", "markdown"), ("docx", "python-docx")):
        try:
            __import__(mod)
        except ImportError:
            return pkg
    return None


def write_rich(f: Path, content: str, root: Path, theme: str = "", allow: Allow = None, template: str = "") -> Optional[str]:
    """Design the document at `f` (.html/.htm/.pdf/.docx). None when this engine cannot (missing library or Chromium): the caller falls back."""
    ext = f.suffix.lower()
    if ext not in (".html", ".htm", ".pdf", ".docx") or rich_available():
        return None
    base = f.parent
    if ext in (".html", ".htm"):
        f.write_text(to_html(content, base, root, theme, allow, template))
        return "designed html"
    if ext == ".docx":
        return to_docx(content, f, base, root, theme, allow, template)
    if not pdf_available():
        return None
    return to_pdf(content, f, base, root, theme, allow, template)


__all__ = ["parse", "to_html", "to_pdf", "to_docx", "write_rich", "THEMES", "ICONS", "COLORS", "docstyle"]
