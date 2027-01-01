"""The look of a designed document, as independent choices that combine freely and work the same in HTML, PDF and DOCX.

Front matter (all optional; anything you set beats the template):

    template: report | executive | proposal | memo | technical | paper | creative | runbook      a ready combination (below)
    theme:    ocean forest sunset slate violet graphite midnight rose emerald corporate mono      colours
    cover:    gradient | band | split | minimal | centered | inline | none                        the front page (inline = a title block, no separate page)
    cards:    soft | outline | filled | flat | minimal                                           cards, stats, callouts
    headings: underline | bar | plain | caps
    font:     sans | serif | classic | modern
    tables:   striped | lines | grid
    density:  compact | normal | airy
    palette:  brand | mono | vivid | pastel | earth | cool | warm | contrast | gray               chart colours (a chart can set its own: palette=...)
    look:     clean | minimal | sharp | bold                                                     chart style;  flow: rounded | sharp | pill | outline (`::: flow look=outline`)

`cover: true` keeps the template's cover; `cover: false` removes it. No dependencies: richdoc.py imports this, never the other way round."""
import re
from typing import Any, Dict, List

AXES: Dict[str, tuple] = {
    "cover": ("gradient", "band", "split", "minimal", "centered", "inline", "none"),
    "cards": ("soft", "outline", "filled", "flat", "minimal"),
    "headings": ("underline", "bar", "plain", "caps"),
    "font": ("sans", "serif", "classic", "modern"),
    "tables": ("striped", "lines", "grid"),
    "density": ("compact", "normal", "airy"),
}
PAGE_COVERS = ("gradient", "band", "split", "minimal", "centered")           # a full front page; inline is a title block, none is nothing
FONTS = {                                                                     # name -> (CSS stack, Word font)
    "sans": ('"Segoe UI","Helvetica Neue",Arial,"Noto Sans",sans-serif', "Calibri"),
    "serif": ('Georgia,"Noto Serif","DejaVu Serif",serif', "Cambria"),
    "classic": ('"Times New Roman",Times,"Liberation Serif",serif', "Times New Roman"),
    "modern": ('Inter,"SF Pro Text","Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif', "Arial"),
}
DEFAULT: Dict[str, str] = {"theme": "ocean", "cover": "gradient", "cards": "soft", "headings": "underline", "font": "sans", "tables": "striped",
                           "density": "normal", "palette": "brand", "look": "clean", "flow": "rounded"}

TEMPLATES: Dict[str, Dict[str, str]] = {
    "report": {"about": "the classic: gradient cover, soft cards, underlined headings, striped tables (the default look)"},
    "executive": {"about": "a short decision document: split cover, flat cards, bar headings, ruled tables, a crisp serif-free page",
                  "theme": "midnight", "cover": "split", "cards": "flat", "headings": "bar", "font": "modern", "tables": "lines", "palette": "contrast"},
    "proposal": {"about": "a client proposal: banded cover, filled cards, bar headings, corporate blue",
                 "theme": "corporate", "cover": "band", "cards": "filled", "headings": "bar", "font": "sans", "tables": "striped", "palette": "cool"},
    "memo": {"about": "an internal memo or note: no cover page, a title block, serif text, compact, quiet cards and ruled tables",
             "theme": "graphite", "cover": "inline", "cards": "minimal", "headings": "plain", "font": "serif", "tables": "lines", "density": "compact", "palette": "gray"},
    "technical": {"about": "engineering docs and design notes: minimal cover, outlined cards, capitalised section heads, grid tables, compact",
                  "theme": "slate", "cover": "minimal", "cards": "outline", "headings": "caps", "font": "sans", "tables": "grid", "density": "compact", "palette": "contrast"},
    "paper": {"about": "an academic or formal paper: centered cover, classic serif, plain headings, ruled tables, airy",
              "theme": "mono", "cover": "centered", "cards": "minimal", "headings": "plain", "font": "classic", "tables": "lines", "density": "airy", "palette": "gray"},
    "creative": {"about": "a bold brochure or pitch: split cover, filled cards, capitalised heads, modern type, vivid charts",
                 "theme": "violet", "cover": "split", "cards": "filled", "headings": "caps", "font": "modern", "tables": "striped", "palette": "vivid", "look": "bold", "flow": "pill"},
    "runbook": {"about": "an operations runbook or how-to: title block, outlined cards, bar headings, grid tables, compact, green",
                "theme": "emerald", "cover": "inline", "cards": "outline", "headings": "bar", "font": "sans", "tables": "grid", "density": "compact", "flow": "outline"},
}


def _clean(value: Any) -> str:
    return str(value).strip().lower() if value is not None else ""


HEX = re.compile(r"#[0-9a-f]{6}")


def brand(meta: dict, theme: Dict[str, str]) -> Dict[str, str]:
    """`theme` with the document's own colours: color: "#rrggbb" replaces the primary one (and the dark and tint shades made from it),
    accent: "#rrggbb" the second one."""
    out = dict(theme)
    color, accent = _clean(meta.get("color")), _clean(meta.get("accent"))
    if HEX.fullmatch(color):
        rgb = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
        out["primary"] = color.upper()
        out["dark"] = "#" + "".join(f"{round(c * 0.5):02X}" for c in rgb)
        out["tint"] = "#" + "".join(f"{round(c * 0.08 + 255 * 0.92):02X}" for c in rgb)
    if HEX.fullmatch(accent):
        out["accent"] = accent.upper()
    return out


def resolve(meta: dict, themes: Any = None) -> Dict[str, str]:
    """The complete set of choices for a document: defaults, then the template, then whatever the front matter says itself."""
    out = dict(DEFAULT)
    tpl = TEMPLATES.get(_clean(meta.get("template")), {})
    out.update({k: v for k, v in tpl.items() if k != "about"})
    for axis, allowed in AXES.items():
        v = meta.get(axis)
        if axis == "cover":
            if v is False or _clean(v) in ("false", "no", "none"):
                out["cover"] = "none"
                continue
            if v is True or _clean(v) in ("true", "yes"):
                if out["cover"] in ("none", "inline"):
                    out["cover"] = "gradient"
                continue
        if _clean(v) in allowed:
            out[axis] = _clean(v)
    for key in ("palette", "look"):
        if _clean(meta.get(key)):
            out[key] = _clean(meta[key])
    if _clean(meta.get("flow")):
        out["flow"] = _clean(meta["flow"])
    th = _clean(meta.get("theme"))
    if th and (themes is None or th in themes):
        out["theme"] = th
    return out


def problems(meta: dict, themes: Any = ()) -> List[str]:
    """Values in the front matter that name nothing: they are ignored (the default or template value is used), so say so."""
    out: List[str] = []
    t = _clean(meta.get("template"))
    if t and t not in TEMPLATES:
        out.append(f"unknown template {t!r}: use {', '.join(TEMPLATES)}")
    for axis, allowed in AXES.items():
        v = meta.get(axis)
        if v in (None, True, False) or _clean(v) in ("true", "false", "yes", "no"):
            continue
        if _clean(v) not in allowed:
            out.append(f"unknown {axis} {_clean(v)!r}: use {', '.join(allowed)}")
    th = _clean(meta.get("theme"))
    if th and themes and th not in themes:
        out.append(f"unknown theme {th!r}: use {', '.join(themes)}")
    for key in ("color", "accent"):
        if _clean(meta.get(key)) and not HEX.fullmatch(_clean(meta.get(key))):
            out.append(f"unknown {key} {_clean(meta.get(key))!r}: use a hex colour such as #1007A0")
    return out


def describe() -> str:
    return "; ".join(f"{n} ({t['about'].split(':')[0]})" for n, t in TEMPLATES.items())
