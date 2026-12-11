"""The grid layout engine as plain geometry: nothing overlaps, groups contain their members, routes avoid other icons."""
import re
import xml.etree.ElementTree as ET

import pytest

from atun.tools.diagrams.layout import NODE_W, Box, assign_columns, layout, render_svg, review, route

NO_ICONS = lambda name: None  # noqa: E731


def spec(nodes, edges=(), groups=()):
    return {"title": "t", "nodes": [dict(zip(("id", "label", "group"), n if isinstance(n, tuple) else (n, n, None), strict=False)) for n in nodes],
            "edges": [{"from": a, "to": b, **(rest[0] if rest else {})} for a, b, *rest in edges], "groups": list(groups)}


def check_geometry(sp):
    nodes, groups, edges, canvas, free = layout(sp, NO_ICONS)
    svg, _, _, routes, _ = render_svg(sp, NO_ICONS)
    ET.fromstring(svg)                                                    # valid XML
    boxes = [n.box for n in nodes.values()]
    for i, a in enumerate(boxes):
        assert canvas.contains(a)
        for b in boxes[i + 1:]:
            assert not a.overlaps(b), "two nodes overlap"
    for g in groups.values():
        for n in nodes.values():
            member, gid = False, n.group
            while gid:
                member |= gid == g.id
                gid = groups[gid].parent
            assert g.box.contains(n.box) if member else not g.box.overlaps(Box(n.box.x + 8, n.box.y + 8, NODE_W - 16, n.box.h - 16)), (g.id, n.id)
    notes, stats = review(nodes, groups, routes, canvas)
    assert stats["overlaps"] == 0 and stats["through_nodes"] == 0, (notes, stats)
    return nodes, groups, stats


def test_columns_follow_the_main_flow_and_supporting_links_sit_beside_their_node():
    sp = spec(["a", "b", "c", "log"], [("a", "b"), ("b", "c"), ("b", "log", {"style": "dashed"})])
    nodes, _, _ = check_geometry(sp)
    assert [nodes[k].col for k in "abc"] == [0, 1, 2] and nodes["log"].col == 2


def test_cycles_and_col_hints_are_handled():
    sp = spec(["a", "b", "c"], [("a", "b"), ("b", "c"), ("c", "a")])
    nodes, _, _ = check_geometry(sp)
    assert sorted(n.col for n in nodes.values()) == [0, 1, 2]                 # the back edge is drawn, not looped on
    sp2 = spec(["a", "b"], [("a", "b")])
    sp2["nodes"][1]["col"] = 4
    assert check_geometry(sp2)[0]["b"].col == 4


def test_hybrid_estate_with_nested_groups_never_overlaps():
    groups = [{"id": "dc", "label": "Data center", "style": "corporate"}, {"id": "cloud", "label": "AWS", "style": "aws-cloud"},
              {"id": "reg", "label": "Region", "style": "region", "parent": "cloud"}, {"id": "vpc", "label": "VPC", "style": "vpc", "parent": "reg"},
              {"id": "az1", "label": "AZ a", "style": "az", "parent": "vpc"}, {"id": "az2", "label": "AZ b", "style": "az", "parent": "vpc"},
              {"id": "saas", "label": "SaaS", "style": "generic"}]
    nodes = [("erp", "ERP", "dc"), ("vpn", "VPN gateway", "dc"), ("tgw", "Transit gateway", "reg"), ("app1", "App a", "az1"), ("db1", "DB a", "az1"),
             ("app2", "App b", "az2"), ("db2", "DB b", "az2"), ("lb", "Load balancer", "vpc"), ("idp", "IdP", "saas"), ("user", "Users", None)]
    edges = [("user", "lb"), ("lb", "app1"), ("lb", "app2"), ("app1", "db1"), ("app2", "db2"), ("db1", "db2", {"style": "dashed", "both": True}),
             ("erp", "vpn"), ("vpn", "tgw"), ("tgw", "app1"), ("idp", "lb", {"style": "dashed"})]
    n, g, stats = check_geometry(spec(nodes, edges, groups))
    assert g["az1"].box.contains(n["app1"].box) and not g["az1"].box.overlaps(g["az2"].box) and g["vpc"].box.contains(g["az2"].box)
    assert len(n) == 10 and stats["through_nodes"] == 0


def test_single_node_and_errors():
    check_geometry(spec(["only"]))
    with pytest.raises(ValueError, match="needs nodes"):
        layout({"nodes": []}, NO_ICONS)
    with pytest.raises(ValueError, match="does not exist"):
        layout(spec(["a"], [("a", "zzz")]), NO_ICONS)
    with pytest.raises(ValueError, match="needs an id"):
        layout({"nodes": [{"label": "x"}]}, NO_ICONS)
    unknown_group = spec([("a", "A", "ghost")])
    assert check_geometry(unknown_group)[0]["a"].group == ""                     # an unknown group is ignored, not a crash


def test_routes_leave_icons_on_their_sides_and_stay_orthogonal():
    sp = spec(["a", "b", "c", "d"], [("a", "b"), ("a", "c"), ("a", "d"), ("b", "d")])
    nodes, groups, edges, canvas, free = layout(sp, NO_ICONS)
    for _e, pts in route(nodes, edges, free):
        assert all(abs(p[0] - q[0]) < 0.01 or abs(p[1] - q[1]) < 0.01 for p, q in zip(pts, pts[1:], strict=False))
    ys = sorted({round(pts[0][1]) for _e, pts in route(nodes, edges, free) if _e["from"] == "a"})
    assert len(ys) == 3                                                         # three edges out of a: three different exit heights


def test_labels_sit_on_horizontal_segments_and_the_svg_is_self_contained():
    sp = spec(["a", "b", "c"], [("a", "b", {"label": "HTTPS", "step": "1"}), ("b", "c", {"label": "gRPC"})])
    svg = render_svg(sp, NO_ICONS)[0]
    assert "HTTPS" in svg and "gRPC" in svg and "<circle" in svg and "http://www.w3.org/2000/svg" in svg
    assert not re.search(r'(?:href|src)="(?!data:|#)[^"]+"', svg)                # no external references


def test_assign_columns_directly():
    from atun.tools.diagrams.layout import N
    nodes = {k: N(k, [k], col=-1) for k in "wxyz"}
    assign_columns(nodes, [{"from": "w", "to": "x"}, {"from": "x", "to": "y"}, {"from": "z", "to": "x", "style": "dashed"}])
    assert [nodes[k].col for k in "wxyz"] == [0, 1, 2, 0]
