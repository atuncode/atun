"""The diagram tools the model calls: `diagram` (architecture, flow, hybrid estates, dependency pictures) and `aws_icons` (find or
copy official AWS icons). Everything else in this package is machinery behind them."""
import json
import re
import shutil
from pathlib import Path
from typing import List, Optional

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.tools.diagrams import graphviz as gv
from atun.tools.diagrams.icons import ensure_pack, find, index, inline_images
from atun.tools.diagrams.render import convert_svg, imports_spec, render_diagram
from atun.tools.documents import approve_write
from atun.tools.web import Web

FORMATS = ("svg", "png", "pdf")


def make_diagram_tools(sess: Session, hooked) -> list:
    def _write(f: Path, path: str, what: str, existed: bool) -> str:
        """Approval + safety copy before a picture is written; '' when it may go ahead."""
        refusal = approve_write(sess, f, path, what)
        if refusal:
            return refusal
        sess.before_mutation()
        f.parent.mkdir(parents=True, exist_ok=True)
        return ""

    def _record(f: Path, existed: bool) -> None:
        if not existed:
            sess.edits.append((sess.rel(f), None))                       # undo_last_edit removes a NEW picture
        sess.mark_read(f)
        spec = next((sess.rel(f.with_suffix(e)) for e in (".json", ".dot") if f.with_suffix(e).exists()), "")
        sess.note_artifact(f, "diagram " + f.suffix.lstrip("."), source=spec, tool="diagram")      # "add the diagram to the document" knows which picture

    @tool
    @hooked
    def diagram(path: str, spec: str = "", kind: str = "spec", overwrite: bool = False) -> str:
        """Draw a diagram to .svg/.png/.pdf (its JSON spec is saved beside it). kind='spec': spec = {"title", "groups": [{"id","label","style","parent"}], "nodes": [{"id","label","sublabel","icon","group","col"}], "edges": [{"from","to","label","step","style":"dashed"}]}. Columns follow solid edges left to right; dashed = supporting links. Group styles: aws-cloud, region, vpc, az, public-subnet, private-subnet, security-group, corporate, generic (nest with parent). icon = an AWS service name (S3, EC2, Lambda, ElasticContainerService...: the official icon is fetched) or, for anything that is not AWS, a word such as browser, user, docker, gpu, database, api, queue, storage, file, globe, lock, cloud, code, gear, ai, mic, server (or leave it out: a matching tile is chosen from the label), so every node has an icon. Pass `spec` as a JSON string or as an object, both work. Aim for 8-16 nodes, number the main flow with step, and fix what the 'review' line reports. kind='imports': this project's package dependencies, from the code. kind='dot': spec is Graphviz DOT. overwrite=true replaces a picture."""
        if sess.plan_only:
            return "plan mode: writing is disabled."
        try:
            f = sess.resolve(path, "write")
            fmt = f.suffix.lower().lstrip(".")
            if fmt not in FORMATS:
                return "error: use a .svg, .png or .pdf file name"
            existed = f.exists()
            if existed and not overwrite:
                if sess.rel(f) in sess.artifacts:
                    return f"REFUSED: {sess.rel(f)} already exists: you drew it earlier in this session. To redraw it call diagram again with the same arguments plus overwrite=true."
                return f"REFUSED: {sess.rel(f)} already exists and is not something you made in this session. Pick another name, or pass overwrite=true to replace it."
            if kind == "dot":
                if not re.search(r"\b(di)?graph\b", spec):
                    return "error: pass valid DOT text in `spec`, e.g. digraph G { a -> b }"
                refusal = _write(f, path, "(new diagram from DOT)", existed)
                if refusal:
                    return refusal
                gv.render_dot(spec, f.resolve())
                _record(f, existed)
                return f"drew {sess.rel(f)} ({f.stat().st_size:,} bytes) from DOT"
            if kind == "imports":
                data = imports_spec(sess)
                if not data["nodes"]:
                    return "no dependencies between the project's own packages were found to draw"
            elif kind == "spec":
                data = json.loads(spec) if spec.strip() else {}
                if not data.get("nodes"):
                    return "error: spec needs nodes (see the tool description for the JSON shape)"
            else:
                return "error: kind must be spec, imports or dot"
            pack = ensure_pack(Web(opener=sess.web_opener)).resolve() if any(n.get("icon") for n in data["nodes"]) else None
            if str(data.get("engine", "grid")).lower() == "graphviz":
                dot_text, variant, metrics, tried, notes = gv.draw(data, fmt, pack)
                refusal = _write(f, path, "(new diagram)", existed)
                if refusal:
                    return refusal
                gv.render_dot(dot_text, f.resolve(), cwd=pack)
                if fmt == "svg":
                    f.write_text(inline_images(f.read_text(), pack))
                src = f.with_suffix(".dot")
                src.write_text(dot_text)
                notes.append(f"graphviz layout {variant.label()} chosen from {tried} tried: {metrics.crossings} crossings, {metrics.through_nodes} lines through nodes")
                _record(f, existed)
                return f"drew {sess.rel(f)} ({f.stat().st_size:,} bytes); source: {sess.rel(src)}\nreview: " + "; ".join(notes)
            svg, nodes, groups, routes, canvas, notes, stats = render_diagram(data, pack)
            refusal = _write(f, path, "(new diagram)", existed)
            if refusal:
                return refusal
            if fmt == "svg":
                f.write_text(svg)
            else:
                convert_svg(svg, f, fmt)
            src = f.with_suffix(".json")
            src.write_text(json.dumps(data, indent=1) + "\n")
            _record(f, existed)
            icons = sum(1 for n in nodes.values() if n.icon)
            return (f"drew {sess.rel(f)} ({f.stat().st_size:,} bytes): {len(nodes)} nodes, {icons} official AWS icons, {len(groups)} groups; "
                    f"spec saved as {sess.rel(src)}\nreview: " + ("; ".join(notes) if notes else
                    f"clean layout ({stats['crossings']} line crossings, nothing overlapping, no line behind an icon)"))
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:300]}"

    @tool
    @hooked
    def aws_icons(query: str, copy_to: str = "") -> str:
        """Find official AWS icons by service name ("EC2, S3, Lambda"); downloads the official package once. copy_to='docs/icons' also copies the SVG and PNG into the project. For whole pictures use diagram."""
        try:
            pack = ensure_pack(Web(opener=sess.web_opener))
            idx = index(pack)
            rows: List[str] = []
            copied: List[str] = []
            for q in [x.strip() for x in query.split(",") if x.strip()]:
                svg, png = find(pack, q, "svg", 3, idx), find(pack, q, "png", 1, idx)
                if not svg:
                    rows.append(f"{q}: no official icon found (try the full service name, e.g. 'Simple Storage Service')")
                    continue
                rows.append(f"{q}: {svg[0].relative_to(pack)}" + (f"  (also: {', '.join(p.stem for p in svg[1:])})" if len(svg) > 1 else ""))
                if copy_to:
                    dest = sess.resolve(copy_to, "write")
                    refusal = approve_write(sess, dest / "x", copy_to, f"(copy official AWS icons into {copy_to})")
                    if refusal:
                        return refusal
                    sess.before_mutation()
                    dest.mkdir(parents=True, exist_ok=True)
                    for f in svg[:1] + png[:1]:
                        shutil.copy2(f, dest / f.name)
                        copied.append(sess.rel(dest / f.name))
            return "\n".join(rows) + (f"\ncopied {len(copied)} files into {copy_to}: " + ", ".join(copied) if copied else "") + f"\n(package: {pack})"
        except Exception as e:
            return f"error: {type(e).__name__}: {str(e)[:300]}"

    return [diagram, aws_icons]


def regenerate(sess: Session, tool_by_name: dict, only: Optional[str] = None) -> List[str]:
    """Redraw every diagram of the project from its saved spec (docs/diagrams/*.json, in the formats already there), and the dependency
    picture from the code. Used by the `diagrams` skill, so the model can keep pictures in step with the project. `tool_by_name` is the
    session's tool set (passed in so this module never imports the registry)."""
    out: List[str] = []
    root = Path(sess.root) / "docs" / "diagrams"
    for spec_file in sorted(root.glob("*.json")) if root.exists() else []:
        if only and only not in spec_file.stem or spec_file.stem == "code_layers":
            continue
        text = spec_file.read_text()
        for ext in (".svg", ".png", ".pdf"):
            target = spec_file.with_suffix(ext)
            if target.exists():
                out.append(tool_by_name["diagram"].invoke({"path": sess.rel(target), "spec": text, "overwrite": True}).splitlines()[0])
    if not only or only in "code_layers":
        for ext in (".svg", ".png"):
            target = root / f"code_layers{ext}"
            if ext == ".svg" or target.exists():
                out.append(tool_by_name["diagram"].invoke({"path": sess.rel(target), "kind": "imports", "overwrite": True}).splitlines()[0])
    return out or ["no diagrams to regenerate: docs/diagrams has no saved specs"]
