"""Diagram quality: every node has an icon (official or a generated tile), labels never sit on each other, on an icon or on a group's title."""
import json
from pathlib import Path

from atun.tools.diagrams.glyphs import GLYPHS, pick_glyph, tile_svg
from atun.tools.diagrams.icons import find
from atun.tools.diagrams.layout import (
    ICON,
    NODE_W,
    PILL_H,
    TITLE_H,
    Box,
    _merge_collinear,
    place_pills,
    render_svg,
    review,
)
from atun.tools.diagrams.render import render_diagram

SPEC = {"title": "Speech-to-Text", "groups": [{"id": "client", "label": "Client", "style": "corporate"}, {"id": "web", "label": "Web tier", "style": "generic"},
                                              {"id": "ai", "label": "AI tier", "style": "generic"}, {"id": "store", "label": "Storage", "style": "generic"}],
        "nodes": [{"id": "browser", "label": "User Browser", "sublabel": "React 19 SPA", "group": "client"},
                  {"id": "pages", "label": "UI Pages", "sublabel": "Dashboard · Upload", "group": "web"},
                  {"id": "api", "label": "REST API Routes", "sublabel": "upload · transcribe", "group": "web"},
                  {"id": "docker", "label": "Docker Container", "group": "ai"}, {"id": "whisper", "label": "faster-whisper", "group": "ai"},
                  {"id": "gpu", "label": "NVIDIA GPU", "icon": "none", "group": "ai"}, {"id": "audio", "label": "audio/", "sublabel": "audio files + .meta.json", "group": "store"},
                  {"id": "mym", "label": "MyMemory API", "sublabel": "free translation"}],
        "edges": [{"from": "browser", "to": "pages", "label": "UI", "step": 1}, {"from": "pages", "to": "api", "label": "HTTP", "step": 2},
                  {"from": "api", "to": "audio", "label": "store", "step": 3}, {"from": "api", "to": "docker", "label": "docker run", "step": 4},
                  {"from": "docker", "to": "whisper", "label": "load model", "step": 5}, {"from": "whisper", "to": "gpu", "label": "infer", "step": 6},
                  {"from": "api", "to": "mym", "label": "translate", "style": "dashed"}]}


def test_the_glyph_chosen_for_a_node_follows_what_it_is():
    cases = {("User Browser", "React 19 SPA"): "browser", ("Developer", ""): "user", ("NVIDIA GPU", "CUDA 14"): "chip", ("Docker Container", "speech-to-text:cuda14"): "container",
             ("ffmpeg / ffprobe", "on-the-fly MP3 transcode"): "gear", ("faster-whisper", "CTranslate2 · large-v3"): "ai", ("REST API Routes", "upload · transcribe · files"): "api",
             ("UI Pages", "Dashboard · Upload · Transcribe · Files"): "browser", ("audio/", "audio files + .meta.json"): "storage", ("transcript/", "timestamped .txt"): "storage",
             ("Postgres", ""): "database", ("MyMemory API", "free translation"): "globe", ("Job queue", ""): "queue", ("Something odd", ""): "container"}
    for (label, sub), glyph in cases.items():
        assert pick_glyph(label, sub) == glyph, (label, sub, pick_glyph(label, sub))
    assert pick_glyph("anything", "", "gpu") == "chip" and pick_glyph("anything", "", "Docker") == "container"       # an explicit word wins over the label
    assert all(g in GLYPHS for g in set(["browser", "user", "chip", "container", "gear", "ai", "api", "storage", "database", "globe", "queue"]))


def test_a_tile_is_a_coloured_square_with_a_white_glyph():
    svg = tile_svg(10, 20, 64, "database")
    assert 'width="64"' in svg and "#C925D1" in svg and 'stroke="#FFFFFF"' in svg and "<ellipse" in svg
    assert "#7AA116" in tile_svg(0, 0, 64, "storage") and "#ED7100" in tile_svg(0, 0, 64, "chip")


def test_camel_case_service_names_find_the_official_icon():
    idx = [("elastic-container-service", Path("ecs.svg"), "Architecture-Service-Icons", 48), ("simple-storage-service", Path("s3.svg"), "Architecture-Service-Icons", 48),
           ("sagemaker", Path("sm.svg"), "Architecture-Service-Icons", 48), ("api-gateway", Path("ag.svg"), "Architecture-Service-Icons", 48),
           ("dynamodb", Path("dd.svg"), "Architecture-Service-Icons", 48)]
    for name, want in (("ElasticContainerService", "ecs.svg"), ("S3", "s3.svg"), ("SageMaker", "sm.svg"), ("ApiGateway", "ag.svg"), ("DynamoDB", "dd.svg"), ("Elastic Container Service", "ecs.svg")):
        assert find(Path("."), name, "svg", 1, idx)[0].name == want, name


def drawn(spec):
    return render_svg(spec, lambda n: None)


def test_every_node_gets_an_icon_tile_and_no_plain_grey_box():
    svg, nodes, groups, routes, canvas = drawn(SPEC)
    assert all(n.glyph for n in nodes.values())
    assert 'fill="#F2F3F3"' not in svg                                   # the old plain box
    assert svg.count("<g transform=\"translate(") >= len(nodes) * 2        # a tile group (and its glyph group) per node


def test_none_is_not_reported_as_a_missing_icon_but_a_wrong_aws_name_is():
    data = json.loads(json.dumps(SPEC))
    data["nodes"].append({"id": "q", "label": "Quantum Toaster", "icon": "Quantum Toaster"})
    data["nodes"].append({"id": "g2", "label": "Second GPU", "icon": "gpu"})
    *_rest, notes, _stats = render_diagram(data, None)
    joined = "\n".join(notes)
    assert "no official icon found for 'Quantum Toaster'" in joined and "generic tile" in joined
    assert "'none'" not in joined and "'gpu'" not in joined


def boxes_of(svg_nodes, groups, routes):
    return [Box(mx - w / 2, my - PILL_H / 2, w, PILL_H) for _e, mx, my, w in place_pills(svg_nodes, routes, groups)]


def test_labels_never_overlap_each_other_an_icon_or_a_group_title():
    svg, nodes, groups, routes, canvas = drawn(SPEC)
    pills = boxes_of(nodes, groups, routes)
    assert len(pills) == len(SPEC["edges"])
    for i in range(len(pills)):
        for j in range(i + 1, len(pills)):
            assert not pills[i].overlaps(pills[j]), (i, j)
    for p in pills:
        assert not any(p.overlaps(Box(n.box.x + (NODE_W - (ICON + 40)) / 2, n.box.y - 3, ICON + 40, n.height + 6)) for n in nodes.values())
        assert not any(p.overlaps(Box(g.box.x, g.box.y, g.box.w, TITLE_H)) for g in groups.values())
    notes, stats = review(nodes, groups, routes, canvas)
    assert stats["label_clashes"] == 0 and stats["overlaps"] == 0


def test_a_label_sits_on_its_own_edge_not_somewhere_else():
    svg, nodes, groups, routes, canvas = drawn(SPEC)
    by_edge = {id(e): pts for e, pts in routes}
    for e, mx, my, _w in place_pills(nodes, routes, groups):
        pts = by_edge[id(e)]
        near = min(abs(mx - px) + abs(my - py) for (ax, ay), (bx, by) in zip(pts, pts[1:], strict=False)
                   for px, py in ((ax + (bx - ax) * t / 10, ay + (by - ay) * t / 10) for t in range(11)))
        assert near < 40, (e.get("label"), near)           # the HTTP label used to float 100px away above its group


def test_one_straight_line_stored_as_two_halves_is_one_segment():
    assert _merge_collinear([(0, 5), (50, 5), (100, 5)]) == [(0, 5), (100, 5)]
    assert _merge_collinear([(0, 5), (50, 5), (50, 40), (50, 90), (80, 90)]) == [(0, 5), (50, 5), (50, 90), (80, 90)]


def test_a_gutter_is_wide_enough_for_the_widest_label_on_a_straight_leg():
    wide = {"nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}], "edges": [{"from": "a", "to": "b", "label": "a very long edge label here", "step": 1}]}
    narrow = {"nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}], "edges": [{"from": "a", "to": "b", "label": "x"}]}
    assert drawn(wide)[4].w > drawn(narrow)[4].w


def test_the_corporate_building_is_only_for_a_corporate_network():
    seen = []
    render_svg(SPEC, lambda n: None, lambda style: (seen.append(style) or Path(__file__)))
    svg_client = render_svg({"groups": [{"id": "g", "label": "Client", "style": "corporate"}], "nodes": [{"id": "a", "label": "A", "group": "g"}]},
                            lambda n: None, lambda style: Path(__file__).parent / "icon.svg")[0]
    assert "icon.svg" not in svg_client and "<image" not in svg_client


def test_a_tiny_jog_does_not_split_a_straight_run_in_two():
    from atun.tools.diagrams.layout import _label_runs
    assert _label_runs([(0, 100), (80, 100), (80, 108), (160, 108)]) == [(0, 100), (160, 100)]
    assert _label_runs([(0, 100), (80, 100), (80, 160), (160, 160)]) == [(0, 100), (80, 100), (80, 160), (160, 160)]      # a real turn stays a turn


def test_a_label_on_a_jogged_edge_sits_on_the_edge_line_not_below_the_group():
    spec = {"groups": [{"id": "g", "label": "Group", "style": "private-subnet"}],
            "nodes": [{"id": "a", "label": "Web servers", "icon": "gear", "group": "g"}, {"id": "b", "label": "API service", "icon": "api", "group": "g"},
                      {"id": "c", "label": "Cache", "icon": "database"}, {"id": "d", "label": "DB", "icon": "database"}],
            "edges": [{"from": "a", "to": "b", "label": "REST", "step": 5}, {"from": "a", "to": "c", "label": "x"}, {"from": "a", "to": "d", "label": "y"}]}
    svg, nodes, groups, routes, canvas = render_svg(spec, lambda n: None)
    for e, mx, my, _w in place_pills(nodes, routes, groups):
        if e.get("label") == "REST":
            a, b = nodes["a"], nodes["b"]
            assert abs(my - a.anchor_y) < 30 and a.box.x < mx < b.box.x + NODE_W                  # beside the two icons, inside their row
