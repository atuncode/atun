"""Icon tiles for nodes that have no official AWS icon (a browser, Docker, a GPU, ffmpeg, a Next.js app, files on disk...).

A diagram that mixes official icons with plain grey boxes looks unfinished. Every node gets a tile of the same size and style as the AWS icons: a
coloured rounded square (the colour says the kind of thing: compute orange, storage green, database purple, AI teal, network magenta, security red,
people and clients dark) with a clean white line glyph. The glyphs are simple shapes drawn here (24x24 grid), not a copied icon set.

`pick_glyph` chooses one from the node's words when the spec does not name one, so a model that only writes labels still gets a finished picture."""
import re
from typing import Dict, Tuple

# name -> SVG elements on a 24x24 grid (stroke only; the tile supplies colour, stroke width and caps)
GLYPHS: Dict[str, str] = {
    "user": '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-4.4 3.6-7 8-7s8 2.6 8 7"/>',
    "browser": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18"/><circle cx="6.2" cy="6.5" r=".5"/><circle cx="8.6" cy="6.5" r=".5"/>',
    "monitor": '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>',
    "server": '<rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" width="18" height="7" rx="2"/><circle cx="7" cy="6.5" r=".6"/><circle cx="7" cy="17.5" r=".6"/>',
    "database": '<ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
    "container": '<path d="M12 3l9 4.5v9L12 21l-9-4.5v-9z"/><path d="M3 7.5l9 4.5 9-4.5M12 12v9"/>',
    "chip": '<rect x="7" y="7" width="10" height="10" rx="1.5"/><path d="M9 3v4M15 3v4M9 17v4M15 17v4M3 9h4M3 15h4M17 9h4M17 15h4"/>',
    "storage": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    "file": '<path d="M6 3h8l5 5v13H6z"/><path d="M14 3v5h5M9 13h7M9 17h7"/>',
    "api": '<path d="M8 7l-5 5 5 5M16 7l5 5-5 5M14 5l-4 14"/>',
    "queue": '<rect x="3" y="6" width="5" height="12" rx="1"/><rect x="9.5" y="6" width="5" height="12" rx="1"/><rect x="16" y="6" width="5" height="12" rx="1"/>',
    "globe": '<circle cx="12" cy="12" r="9"/><ellipse cx="12" cy="12" rx="4" ry="9"/><path d="M3 12h18"/>',
    "lock": '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    "shield": '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>',
    "cloud": '<path d="M7 18a4 4 0 0 1 0-8 5 5 0 0 1 9.5-1A4.5 4.5 0 0 1 17 18z"/>',
    "code": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 10l3 2.5L7 15M13 15h4"/>',
    "search": '<circle cx="11" cy="11" r="6"/><path d="M16 16l5 5"/>',
    "mail": '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/>',
    "gear": '<circle cx="12" cy="12" r="3"/><circle cx="12" cy="12" r="6.5"/><path d="M12 2v3.5M12 18.5V22M2 12h3.5M18.5 12H22M4.9 4.9l2.4 2.4M16.7 16.7l2.4 2.4M4.9 19.1l2.4-2.4M16.7 7.3l2.4-2.4"/>',
    "ai": '<path d="M12 3l2 6 6 2-6 2-2 6-2-6-6-2 6-2z"/><path d="M19 3v4M17 5h4"/>',
    "mic": '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/>',
    "chart": '<path d="M4 4v16h16"/><path d="M8 16v-5M12 16V8M16 16v-3"/>',
}

# colour of the tile by kind (AWS category colours); the dark default is for people, clients and anything generic
INK, COMPUTE, STORAGE, DATABASE, NETWORK, AI, SECURITY = "#232F3E", "#ED7100", "#7AA116", "#C925D1", "#E7157B", "#01A88D", "#DD344C"
COLORS: Dict[str, str] = {
    "container": COMPUTE, "chip": COMPUTE, "server": COMPUTE, "gear": COMPUTE, "storage": STORAGE, "file": STORAGE, "database": DATABASE,
    "queue": NETWORK, "api": NETWORK, "globe": NETWORK, "cloud": NETWORK, "ai": AI, "mic": AI, "shield": SECURITY, "lock": SECURITY,
    "user": INK, "browser": INK, "monitor": INK, "code": INK, "search": INK, "mail": INK, "chart": INK,
}

# words a spec may use as `icon` for a generic glyph (or that mean one)
HINTS: Dict[str, str] = {
    "docker": "container", "k8s": "container", "kubernetes": "container", "pod": "container", "container": "container", "cube": "container", "box": "container",
    "gpu": "chip", "cpu": "chip", "chip": "chip", "cuda": "chip", "nvidia": "chip", "accelerator": "chip",
    "db": "database", "database": "database", "sql": "database", "cache": "database", "redis": "database",
    "browser": "browser", "client": "browser", "frontend": "browser", "web": "browser", "ui": "browser", "app": "browser", "spa": "browser",
    "user": "user", "users": "user", "person": "user", "people": "user", "developer": "user", "admin": "user", "customer": "user",
    "internet": "globe", "globe": "globe", "external": "globe", "saas": "globe", "http": "globe",
    "server": "server", "vm": "server", "host": "server", "storage": "storage", "folder": "storage", "disk": "storage", "files": "storage",
    "file": "file", "document": "file", "api": "api", "rest": "api", "gateway": "api", "queue": "queue", "stream": "queue", "kafka": "queue",
    "lock": "lock", "secret": "lock", "key": "lock", "security": "shield", "shield": "shield", "firewall": "shield", "auth": "shield",
    "cloud": "cloud", "code": "code", "terminal": "code", "cli": "code", "script": "code", "search": "search", "mail": "mail", "email": "mail",
    "gear": "gear", "worker": "gear", "job": "gear", "ai": "ai", "model": "ai", "llm": "ai", "ml": "ai", "mic": "mic", "audio": "mic",
    "speech": "mic", "monitor": "monitor", "chart": "chart", "metrics": "chart", "monitoring": "chart",
}

# keyword rules on the node's own words, most specific first
RULES: Tuple[Tuple[str, str], ...] = (
    (r"\bbrowsers?\b", "browser"),
    (r"\b(users?|persons?|people|customers?|developers?|admins?|operators?|humans?|actors?|employees?)\b", "user"),
    (r"\b(databases?|db|sql|postgres(ql)?|mysql|sqlite|mongo(db)?|dynamo\w*|redis|datastore|cache)\b", "database"),
    (r"\b(gpu|cuda|nvidia|cpu|tpu|accelerators?)\b", "chip"),
    (r"\b(docker|containers?|pods?|kubernetes|k8s)\b", "container"),
    (r"\b(models?|llm|whisper|inference|neural|gpt|qwen|embeddings?|machine learning|ai)\b", "ai"),
    (r"\b(queues?|streams?|kafka|sqs|topics?|events?|messages?)\b", "queue"),
    (r"\b(ffmpeg|ffprobe|transcod\w*|convert\w*|workers?|jobs?|cron|scheduler|processor|pipeline)\b", "gear"),
    (r"\b(external|third.party|saas|internet|public|translat\w*|mymemory|webhook)\b", "globe"),
    (r"\b(api|apis|rest|routes?|endpoints?|gateway|graphql|grpc)\b", "api"),
    (r"\b(ui|pages?|frontend|front.end|web ?app|spa|dashboard|react|next\.?js|vue|angular|client|website)\b", "browser"),
    (r"(/\s*$|\b(files?|folders?|director(y|ies)|storage|buckets?|disk|volumes?|uploads?|filesystem|blobs?)\b|\.(json|txt|wav|mp3)\b)", "storage"),
    (r"\b(transcri(be|bing|ption)|speech|voice|microphone|stt)\b", "mic"),
    (r"\b(security|firewall|waf|auth\w*|iam|identity|sso)\b", "shield"),
    (r"\b(secrets?|vault|keys?|kms|certificates?)\b", "lock"),
    (r"\b(cli|terminal|shell|scripts?|python|node(\.js)?|code|sdk)\b", "code"),
    (r"\b(search|index|elastic\w*|opensearch)\b", "search"),
    (r"\b(mail|email|smtp|ses|notifications?)\b", "mail"),
    (r"\b(monitor\w*|metrics?|logs?|observability|grafana|dashboards?)\b", "chart"),
    (r"\b(servers?|vm|hosts?|instances?|ec2)\b", "server"),
    (r"\b(cloud)\b", "cloud"),
)


def pick_glyph(label: str, sublabel: str = "", hint: str = "") -> str:
    """The glyph for a node: the spec's own word for it (`icon: "gpu"`), else the best keyword rule on its label, then its sublabel; a cube when nothing fits."""
    h = re.sub(r"[^a-z0-9]+", "", (hint or "").lower())
    if h in HINTS:
        return HINTS[h]
    for text in (label, f"{label} {sublabel}"):
        t = text.lower()
        for pattern, glyph in RULES:
            if re.search(pattern, t):
                return glyph
    return "container"


def tile_svg(x: float, y: float, size: float, glyph: str) -> str:
    """The icon tile at (x, y): a coloured rounded square with the white glyph centred in it, in the proportions of AWS's own icons."""
    body = GLYPHS.get(glyph) or GLYPHS["container"]
    color = COLORS.get(glyph, INK)
    scale = size * 0.56 / 24
    off = (size - 24 * scale) / 2
    return (f'<g transform="translate({x:.1f},{y:.1f})"><rect width="{size:.0f}" height="{size:.0f}" rx="6" fill="{color}"/>'
            f'<g transform="translate({off:.1f},{off:.1f}) scale({scale:.3f})" fill="none" stroke="#FFFFFF" stroke-width="1.6" '
            f'stroke-linecap="round" stroke-linejoin="round">{body}</g></g>')
