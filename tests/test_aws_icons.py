"""Official AWS icons: package discovery from the page, safe extraction, name matching, and diagrams with embedded icons."""
import io
import json
import re
import shutil
import zipfile

import pytest

from atun.runtime.session import Session
from atun.tools.diagrams.icons import ensure_pack, find, index, inline_images, pack_dir
from atun.tools.registry import make_tools
from atun.tools.web import Web

SVG = (b'<?xml version="1.0" encoding="UTF-8"?>\n<svg width="64px" height="64px" viewBox="0 0 64 64" version="1.1" xmlns="http://www.w3.org/2000/svg" '
       b'xmlns:xlink="http://www.w3.org/1999/xlink"><title>icon</title><rect width="64" height="64" fill="#ED7100"/></svg>')
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63fcffff3f0300050001a5f645400000000049454e44ae426082")
PAGE = '<html><a href="/content/Microsoft-PPTx-toolkits_1.zip">ppt</a><a href="https://d1.awsstatic.com/x/Icon-package_07312026.abc.zip">Icon package</a></html>'


def package_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        base = "Architecture-Service-Icons_07312026/"
        for name in ("Arch_Compute/48/Arch_Amazon-EC2_48", "Arch_Compute/64/Arch_Amazon-EC2_64", "Arch_Storage/48/Arch_Amazon-Simple-Storage-Service_48",
                     "Arch_Compute/48/Arch_AWS-Lambda_48", "Arch_Security/48/Arch_AWS-Identity-and-Access-Management_48",
                     "Arch_Management/48/Arch_Amazon-CloudWatch_48"):
            z.writestr(base + name + ".svg", SVG)
            z.writestr(base + name + ".png", PNG)
        z.writestr("Resource-Icons_07312026/Res_Compute/Res_Amazon-EC2_Instances_48.svg", SVG)
        z.writestr("Architecture-Group-Icons_07312026/AWS-Cloud_32.svg", SVG)
        z.writestr("__MACOSX/Architecture-Service-Icons_07312026/._Arch_Amazon-EC2_48.svg", b"junk")
        z.writestr("../../evil.txt", b"escape attempt")
    return buf.getvalue()


class Opener:
    def __init__(self):
        self.urls = []

    def __call__(self, req, timeout):
        self.urls.append(req.full_url)

        class R:
            headers = {"Content-Type": "application/zip"}

            def __init__(s, body):
                s.body = body

            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def read(s, n=-1):
                return s.body
        return R(PAGE.encode() if "aws.amazon.com" in req.full_url else package_zip())


@pytest.fixture
def pack(monkeypatch, tmp_path):
    web = Web(opener=Opener(), check=lambda u: None)
    return ensure_pack(web), web


def test_package_is_found_on_the_page_extracted_safely_and_cached(pack, tmp_path):
    d, web = pack
    assert (d / ".ready").exists() and "Icon-package_07312026" in (d / ".ready").read_text()
    assert not (d / "__MACOSX").exists() and not list(tmp_path.rglob("evil.txt"))          # junk skipped, traversal blocked
    before = len(web.opener.urls)
    assert ensure_pack(web) == d and len(web.opener.urls) == before                        # cached: no new download


def test_service_names_map_to_the_right_official_icon(pack):
    d, _ = pack
    idx = index(d)
    name = lambda q, fmt="svg": [p.name for p in find(d, q, fmt, 3, idx)]  # noqa: E731
    assert name("EC2")[0] == "Arch_Amazon-EC2_48.svg"                                      # service icon, 48 px, before Resource-Icons
    assert name("S3")[0] == "Arch_Amazon-Simple-Storage-Service_48.svg"
    assert name("Lambda")[0] == "Arch_AWS-Lambda_48.svg" and name("IAM")[0] == "Arch_AWS-Identity-and-Access-Management_48.svg"
    assert name("CloudWatch")[0] == "Arch_Amazon-CloudWatch_48.svg" and name("S3", "png")[0].endswith(".png")
    assert find(d, "NoSuchService", "svg", 3, idx) == []


def test_inline_images_makes_the_svg_self_contained(tmp_path):
    f = tmp_path / "a.svg"
    f.write_bytes(SVG)
    out = inline_images(f'<image xlink:href="{f}" width="38"/><a href="https://x.org">l</a><image href="/missing.svg"/>')
    assert 'xlink:href="data:image/svg+xml;base64,' in out and 'href="https://x.org"' in out and 'href="/missing.svg"' in out


def _tools(tmp_path):
    s = Session(root=tmp_path / "proj", mode="auto")
    (tmp_path / "proj").mkdir()
    s.web_opener = Opener()
    return s, {x.name: x for x in make_tools(s)}


SPEC = {"title": "Agent on AWS",
        "groups": [{"id": "vpc", "label": "VPC", "style": "vpc"}, {"id": "priv", "label": "Private subnet", "style": "private-subnet", "parent": "vpc"}],
        "nodes": [{"id": "dev", "label": "Developer"}, {"id": "ec2", "label": "Agent runtime", "icon": "EC2", "group": "priv"},
                  {"id": "s3", "label": "Session state", "icon": "S3"}, {"id": "mystery", "label": "Mystery", "icon": "Quantum Toaster"}],
        "edges": [{"from": "dev", "to": "ec2", "label": "SSH", "step": "1"}, {"from": "ec2", "to": "s3"}]}


@pytest.fixture
def no_ssrf(monkeypatch):
    import atun.tools.web as webmod
    monkeypatch.setattr(webmod, "check_url", lambda u: None)
    yield
    shutil.rmtree(pack_dir(), ignore_errors=True)


def test_aws_icons_tool_finds_and_copies(tmp_path, no_ssrf):
    s, t = _tools(tmp_path)
    out = t["aws_icons"].invoke({"query": "EC2, S3, Teleporter", "copy_to": "docs/icons"})
    assert "EC2: Architecture-Service-Icons_07312026/Arch_Compute/48/Arch_Amazon-EC2_48.svg" in out and "Teleporter: no official icon found" in out
    assert (tmp_path / "proj/docs/icons/Arch_Amazon-EC2_48.svg").exists() and (tmp_path / "proj/docs/icons/Arch_Amazon-EC2_48.png").exists()


def test_diagram_tool_default_engine_draws_svg_with_embedded_icons_and_a_review(tmp_path, no_ssrf):
    s, t = _tools(tmp_path)
    res = t["diagram"].invoke({"path": "docs/arch.svg", "spec": json.dumps(SPEC)})
    assert "drew docs/arch.svg" in res and "2 official AWS icons" in res and "2 groups" in res and "spec saved as docs/arch.json" in res
    assert "no official icon found for 'Quantum Toaster'" in res and "review:" in res
    svg = (tmp_path / "proj/docs/arch.svg").read_text()
    assert len(re.findall(r"data:image/svg\+xml;base64,", svg)) >= 2 and "Agent runtime" in svg and "Private subnet" in svg and "SSH" in svg
    assert json.loads((tmp_path / "proj/docs/arch.json").read_text())["title"] == "Agent on AWS"            # editable source of the picture
    assert "REFUSED" in t["diagram"].invoke({"path": "docs/arch.svg", "spec": json.dumps(SPEC)})
    assert "refers to a node that does not exist" in t["diagram"].invoke({"path": "docs/bad.svg", "spec": json.dumps({"nodes": [{"id": "a"}], "edges": [{"from": "a", "to": "zzz"}]})})
    assert "use a .svg" in t["diagram"].invoke({"path": "docs/x.txt", "spec": json.dumps(SPEC)})
    assert "removed new file" in t["undo_last_edit"].invoke({})


@pytest.mark.skipif(not any(shutil.which(c) for c in ("rsvg-convert", "inkscape", "magick", "convert")), reason="no SVG converter")
def test_diagram_tool_png(tmp_path, no_ssrf):
    s, t = _tools(tmp_path)
    assert "drew docs/arch.png" in t["diagram"].invoke({"path": "docs/arch.png", "spec": json.dumps(SPEC)})
    assert (tmp_path / "proj/docs/arch.png").read_bytes()[:4] == b"\x89PNG"


@pytest.mark.skipif(not shutil.which("dot"), reason="graphviz missing")
def test_graphviz_engine_still_available_for_free_form_graphs(tmp_path, no_ssrf):
    s, t = _tools(tmp_path)
    out = t["diagram"].invoke({"path": "docs/g.svg", "spec": json.dumps({**SPEC, "engine": "graphviz"})})
    assert "drew docs/g.svg" in out and "graphviz layout" in out and (tmp_path / "proj/docs/g.dot").exists()
    assert len(re.findall(r"data:image/svg\+xml;base64,", (tmp_path / "proj/docs/g.svg").read_text())) == 2
