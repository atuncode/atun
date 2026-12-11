"""The official AWS architecture icon package: found on AWS's own page, downloaded once, cached, matched by service name.

Nothing here draws anything; the engines (layout.py, graphviz.py) ask for an icon file by name."""
import base64
import os
import re
import shutil
import urllib.parse
import zipfile
from pathlib import Path
from typing import List, Optional, Tuple

from atun.config import state_dir
from atun.tools.web import Web

PAGE = "https://aws.amazon.com/architecture/icons/"
ALIASES = {
    "s3": "simple-storage-service", "ec2": "ec2", "rds": "rds", "iam": "identity-and-access-management", "vpc": "virtual-private-cloud",
    "alb": "elastic-load-balancing", "elb": "elastic-load-balancing", "nlb": "elastic-load-balancing", "ecs": "elastic-container-service",
    "eks": "elastic-kubernetes-service", "ecr": "elastic-container-registry", "sqs": "simple-queue-service",
    "sns": "simple-notification-service", "kms": "key-management-service", "apigateway": "api-gateway", "api-gateway": "api-gateway",
    "route53": "route-53", "cloudwatch": "cloudwatch", "cloudtrail": "cloudtrail", "secrets": "secrets-manager",
    "secretsmanager": "secrets-manager", "ssm": "systems-manager", "efs": "efs", "ebs": "elastic-block-store", "waf": "waf",
    "lambda": "lambda", "dynamodb": "dynamodb", "cloudfront": "cloudfront", "bedrock": "bedrock", "sagemaker": "sagemaker",
    "fargate": "fargate", "codebuild": "codebuild", "codepipeline": "codepipeline", "eventbridge": "eventbridge",
    "cognito": "cognito", "athena": "athena", "glue": "glue", "redshift": "redshift", "kinesis": "kinesis-data-streams",
    "step-functions": "step-functions", "stepfunctions": "step-functions", "nat": "nat-gateway", "internet-gateway": "internet-gateway",
    "user": "user", "users": "users", "developer": "user", "client": "client", "server": "server", "internet": "internet",
}
KIND_ORDER = ("Architecture-Service-Icons", "Architecture-Group-Icons", "Category-Icons", "Resource-Icons")


GROUP_ICON_FILES = {"aws-cloud": "AWS-Cloud", "region": "Region", "vpc": "Virtual-private-cloud-VPC", "public-subnet": "Public-subnet",
                    "private-subnet": "Private-subnet", "security-group": "Security-group", "autoscaling": "Auto-Scaling-group",
                    "corporate": "Corporate-data-center"}


def pack_dir() -> Path:
    return state_dir() / "icons" / "aws"


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> int:
    n = 0
    root = dest.resolve()
    for info in zf.infolist():
        name = info.filename
        if info.is_dir() or name.startswith("__MACOSX") or "/." in name or name.startswith("."):
            continue
        target = (dest / name).resolve()
        if root not in target.parents:                       # a path trying to leave the folder
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)
        n += 1
    return n


def ensure_pack(web: Web) -> Path:
    """The extracted official icon package (downloaded from AWS's page once; the link is read from the page, never guessed)."""
    d = pack_dir()
    if (d / ".ready").exists():
        return d
    from html.parser import HTMLParser

    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.urls: List[str] = []

        def handle_starttag(self, tag, attrs):
            h = dict(attrs).get("href") or ""
            if tag == "a" and h.lower().split("?")[0].endswith(".zip"):
                self.urls.append(urllib.parse.urljoin(PAGE, h))
    p = Links()
    p.feed(web.get(PAGE))
    pick = next((u for u in p.urls if "icon-package" in u.lower()), next((u for u in p.urls if "icon" in u.lower()), None))
    if not pick:
        raise ValueError("the AWS icons page no longer lists an icon package zip; download it manually from " + PAGE)
    data, _ = web.get_bytes(pick, limit=80_000_000)
    import io
    d.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        count = _safe_extract(zf, d)
    (d / ".ready").write_text(f"{pick}\n{count} files\n")
    return d


def _norm(name: str) -> str:
    n = Path(name).stem.lower()
    n = re.sub(r"_(\d+)(_dark|_light)?$", "", n)
    n = re.sub(r"^(arch|res)_", "", n)
    n = re.sub(r"^(amazon|aws)-", "", n)
    return n


def index(pack: Path) -> List[Tuple[str, Path, str, int]]:
    """(normalised name, file, kind, size) for every svg/png in the package."""
    rows = []
    for f in pack.rglob("*"):
        if f.suffix.lower() not in (".svg", ".png") or "__MACOSX" in f.parts:
            continue
        kind = next((k for k in KIND_ORDER if any(k in part for part in f.parts)), "other")
        m = re.search(r"_(\d+)(?:_dark|_light)?\.(?:svg|png)$", f.name) or re.search(r"/(\d+)/", str(f))
        rows.append((_norm(f.name), f, kind, int(m.group(1)) if m else 0))
    return rows


def find(pack: Path, query: str, fmt: str = "svg", limit: int = 5, idx: Optional[list] = None) -> List[Path]:
    """Best official icons for a service name: exact names first, then names containing every word; services before groups
    before categories before resources; 48 px preferred."""
    idx = idx if idx is not None else index(pack)
    q = re.sub(r"[^a-z0-9]+", "-", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", query).lower()).strip("-")        # ElasticContainerService -> elastic-container-service
    want = ALIASES.get(q.replace("-", ""), ALIASES.get(q, q))
    words = [w for w in re.split(r"-", want) if w]
    scored: List[tuple] = []
    for name, f, kind, size in idx:
        if f.suffix.lower() != "." + fmt or name.endswith("_dark"):
            continue
        score: float
        if name == want:
            score = 0
        elif all(w in name.split("-") or w in name for w in words):
            score = 1 + abs(len(name) - len(want)) / 100
        else:
            continue
        kr = KIND_ORDER.index(kind) if kind in KIND_ORDER else 9
        scored.append((score, kr, abs((size or 48) - 48), name, f))
    scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    out: List[Path] = []
    for *_, f in scored:
        if f not in out:
            out.append(f)
    return out[:limit]


def inline_images(svg: str, base: Optional[Path] = None) -> str:
    """Replace image file references in an SVG by data URIs so the file is self-contained."""
    def sub(m):
        path = m.group(2)
        if path.startswith("data:"):
            return m.group(0)
        if base is not None and not os.path.isabs(path):
            path = str(base / path)
        if not os.path.isfile(path):
            return m.group(0)
        mime = "image/svg+xml" if path.lower().endswith(".svg") else "image/png"
        return f'{m.group(1)}="data:{mime};base64,{base64.b64encode(Path(path).read_bytes()).decode()}"'
    return re.sub(r'(xlink:href|href)="([^"]+)"', sub, svg)
