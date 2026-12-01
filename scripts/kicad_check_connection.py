"""Read two named pads and their copper connectivity from a saved KiCad board."""
from __future__ import annotations

import argparse
import json
import math
import pathlib

import kicad_rules_geom as rg
import kicad_sexp as sexp

_CONNECT_TOL = 0.02


def _pad_copper_layers(pad, all_copper: list[str]) -> set[str]:
    node = sexp.child(pad, "layers")
    if not node:
        return set()
    out: set[str] = set()
    for raw in node[1:]:
        name = str(raw)
        if name == "*.Cu":
            out.update(all_copper)
        elif name.endswith(".Cu"):
            out.add(name)
    return out


def _point_in_poly(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    if len(poly) < 3:
        return False
    x1, y1 = poly[-1]
    for x2, y2 in poly:
        if (y1 > y) != (y2 > y):
            x_int = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < x_int:
                inside = not inside
        x1, y1 = x2, y2
    return inside


def _dist_pt_seg(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _segs_intersect(a1: tuple[float, float], a2: tuple[float, float], b1: tuple[float, float], b2: tuple[float, float]) -> bool:
    def orient(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    o1, o2 = orient(a1, a2, b1), orient(a1, a2, b2)
    o3, o4 = orient(b1, b2, a1), orient(b1, b2, a2)
    return (o1 * o2 < 0.0) and (o3 * o4 < 0.0)


def _dist_seg_seg(a1: tuple[float, float], a2: tuple[float, float], b1: tuple[float, float], b2: tuple[float, float]) -> float:
    if _segs_intersect(a1, a2, b1, b2):
        return 0.0
    return min(
        _dist_pt_seg(a1[0], a1[1], b1[0], b1[1], b2[0], b2[1]),
        _dist_pt_seg(a2[0], a2[1], b1[0], b1[1], b2[0], b2[1]),
        _dist_pt_seg(b1[0], b1[1], a1[0], a1[1], a2[0], a2[1]),
        _dist_pt_seg(b2[0], b2[1], a1[0], a1[1], a2[0], a2[1]),
    )


def _pad_touches_pt(pad: dict, x: float, y: float, extra: float) -> bool:
    cx, cy = pad["center"]
    u, v = rg.world_to_local(cx, cy, pad["angle_deg"], x, y)
    hx, hy = pad["size"][0] * 0.5 + extra, pad["size"][1] * 0.5 + extra
    return abs(u) <= hx and abs(v) <= hy


def _seg_hits_aabb(ax: float, ay: float, bx: float, by: float, hx: float, hy: float) -> bool:
    """Exact Liang-Barsky segment vs centered AABB [-hx, hx] x [-hy, hy] test."""
    dx, dy = bx - ax, by - ay
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, ax + hx), (dx, hx - ax), (-dy, ay + hy), (dy, hy - ay)):
        if abs(p) <= 1e-12:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    return t0 <= t1


def _pad_touches_seg(pad: dict, a: tuple[float, float], b: tuple[float, float], width: float) -> bool:
    cx, cy = pad["center"]
    ax, ay = rg.world_to_local(cx, cy, pad["angle_deg"], a[0], a[1])
    bx, by = rg.world_to_local(cx, cy, pad["angle_deg"], b[0], b[1])
    hx = pad["size"][0] * 0.5 + width * 0.5 + _CONNECT_TOL
    hy = pad["size"][1] * 0.5 + width * 0.5 + _CONNECT_TOL
    return _seg_hits_aabb(ax, ay, bx, by, hx, hy)


def _pads_overlap(p1: dict, p2: dict) -> bool:
    if not (p1["layers"] & p2["layers"]):
        return False
    r1 = max(p1["size"][0], p1["size"][1]) * 0.5
    r2 = max(p2["size"][0], p2["size"][1]) * 0.5
    return math.hypot(p1["center"][0] - p2["center"][0], p1["center"][1] - p2["center"][1]) <= r1 + r2 + _CONNECT_TOL


def load_board(board_path: str | pathlib.Path) -> dict:
    """Parse a saved .kicad_pcb into pads, segments, arcs, vias, and filled zones."""
    root = sexp.parse(pathlib.Path(board_path).read_text(encoding="utf-8"))
    all_copper = sexp.copper_layers(root) or ["F.Cu", "B.Cu"]
    net_map = rg.board_net_map(root)
    pads: list[dict] = []
    for fp in sexp.children(root, "footprint"):
        ref = sexp.prop(fp, "Reference") or ""
        if not ref:
            for txt in sexp.children(fp, "fp_text"):
                if len(txt) >= 3 and txt[1] == "reference":
                    ref = str(txt[2])
                    break
        at = sexp.child(fp, "at") or ["at", "0", "0", "0"]
        fx, fy = float(at[1]), float(at[2])
        frot = float(at[3]) if len(at) >= 4 else 0.0
        for idx, pad in enumerate(sexp.children(fp, "pad")):
            if len(pad) < 4:
                continue
            pat = sexp.child(pad, "at") or ["at", "0", "0"]
            px, py = float(pat[1]), float(pat[2])
            prot = float(pat[3]) if len(pat) >= 4 else 0.0
            bx, by = rg.local_to_world(fx, fy, frot, px, py)
            off = sexp.child(pad, "offset")
            if off and len(off) >= 3:
                try:
                    bx, by = rg.local_to_world(bx, by, prot, float(off[1]), float(off[2]))
                except ValueError:
                    pass
            sz = sexp.child(pad, "size") or ["size", "0", "0"]
            sx, sy = float(sz[1]), float(sz[2])
            rr = sexp.child(pad, "roundrect_rratio")
            ratio = float(rr[1]) if rr and len(rr) >= 2 else (0.25 if pad[3] == "roundrect" else 0.0)
            layers = _pad_copper_layers(pad, all_copper)
            primary = "F.Cu" if "F.Cu" in layers else (next(iter(sorted(layers)), "F.Cu"))
            pads.append({
                "id": f"pad:{ref}.{pad[1]}:{idx}:{bx:.4f},{by:.4f}",
                "name": f"{ref}.{pad[1]}",
                "kind": str(pad[2]),
                "shape": str(pad[3]),
                "center": (bx, by),
                "size": (sx, sy),
                "angle_deg": prot,
                "round_ratio": ratio,
                "net": rg.resolve_item_net(pad, net_map),
                "layers": layers,
                "layer": primary,
            })
    segments: list[dict] = []
    for seg in sexp.children(root, "segment"):
        st = sexp.child(seg, "start")
        en = sexp.child(seg, "end")
        w = sexp.child(seg, "width")
        ly = sexp.child(seg, "layer")
        if st and en and ly:
            segments.append({
                "a": (float(st[1]), float(st[2])),
                "b": (float(en[1]), float(en[2])),
                "width": float(w[1]) if w and len(w) >= 2 else 0.2,
                "layer": str(ly[1]),
                "net": rg.resolve_item_net(seg, net_map),
            })
    arcs: list[dict] = []
    for arc in sexp.children(root, "arc"):
        st = sexp.child(arc, "start")
        md = sexp.child(arc, "mid")
        en = sexp.child(arc, "end")
        w = sexp.child(arc, "width")
        ly = sexp.child(arc, "layer")
        if st and en and ly:
            arcs.append({
                "a": (float(st[1]), float(st[2])),
                "mid": (float(md[1]), float(md[2])) if md and len(md) >= 3 else (float(st[1]), float(st[2])),
                "b": (float(en[1]), float(en[2])),
                "width": float(w[1]) if w and len(w) >= 2 else 0.2,
                "layer": str(ly[1]),
                "net": rg.resolve_item_net(arc, net_map),
            })
    vias: list[dict] = []
    for via in sexp.children(root, "via"):
        at = sexp.child(via, "at")
        sz = sexp.child(via, "size")
        ly = sexp.child(via, "layers")
        if at:
            vlayers = set(all_copper)
            if ly and len(ly) >= 3:
                l0, l1 = str(ly[1]), str(ly[2])
                if l0 in all_copper and l1 in all_copper:
                    i0, i1 = all_copper.index(l0), all_copper.index(l1)
                    vlayers = set(all_copper[min(i0, i1):max(i0, i1) + 1])
            vias.append({
                "center": (float(at[1]), float(at[2])),
                "size": float(sz[1]) if sz and len(sz) >= 2 else 0.6,
                "layers": vlayers,
                "net": rg.resolve_item_net(via, net_map),
            })
    zones: list[dict] = []
    for zone in sexp.children(root, "zone"):
        if sexp.child(zone, "keepout") is not None:
            continue
        znet = rg.resolve_item_net(zone, net_map)
        for fp in sexp.children(zone, "filled_polygon"):
            ly = sexp.child(fp, "layer")
            pts_node = sexp.child(fp, "pts")
            if ly and pts_node:
                pts = [(float(p[1]), float(p[2])) for p in pts_node[1:] if isinstance(p, list) and len(p) >= 3 and p[0] == "xy"]
                if len(pts) >= 3:
                    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                    zones.append({"net": znet, "layer": str(ly[1]), "bbox": (min(xs), min(ys), max(xs), max(ys)), "pts": pts})
    return {"pads": pads, "segments": segments, "arcs": arcs, "vias": vias, "zones": zones}


def named_pad_groups(board, start: str, end: str, net: str) -> dict[str, list]:
    """Collect all pads matching `start` and `end` (allowing multi-pad same-number footprints)."""
    if start == end:
        raise ValueError(f"expected two distinct pads on the board: {start}, {end}")
    groups: dict[str, list] = {start: [], end: []}
    if not isinstance(board, dict):
        for pad in board.GetPads():
            name = f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"
            if name in groups:
                if pad.GetNetname() != net:
                    raise ValueError(f"{name} is on {pad.GetNetname()!r}, expected {net!r}")
                groups[name].append(pad)
    else:
        for pad in board["pads"]:
            name = pad["name"]
            if name in groups:
                if pad["net"] != net:
                    raise ValueError(f"{name} is on {pad['net']!r}, expected {net!r}")
                groups[name].append(pad)
    if not groups[start] or not groups[end]:
        raise ValueError(f"expected two distinct pads on the board: {start}, {end}")
    return groups


def named_pads(board, start: str, end: str, net: str) -> dict:
    groups = named_pad_groups(board, start, end, net)
    for name in (start, end):
        if len(groups[name]) > 1:
            raise ValueError(f"{name} occurs more than once on this board")
    return {start: groups[start][0], end: groups[end][0]}


def _sample_arc(a: tuple[float, float], mid: tuple[float, float], b: tuple[float, float], steps: int = 8) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Approximate circular arc through (a, mid, b) as `steps` consecutive chords."""
    ax, ay = a
    mx, my = mid
    bx, by = b
    d = 2.0 * (ax * (my - by) + mx * (by - ay) + bx * (ay - my))
    if abs(d) < 1e-9:
        return [(a, mid), (mid, b)]
    ux = ((ax * ax + ay * ay) * (my - by) + (mx * mx + my * my) * (by - ay) + (bx * bx + by * by) * (ay - my)) / d
    uy = ((ax * ax + ay * ay) * (bx - mx) + (mx * mx + my * my) * (ax - bx) + (bx * bx + by * by) * (mx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    if r <= 1e-9 or r > 1e5:
        return [(a, mid), (mid, b)]
    t0 = math.atan2(ay - uy, ax - ux)
    tm = math.atan2(my - uy, mx - ux)
    t1 = math.atan2(by - uy, bx - ux)
    def norm(delta: float) -> float:
        return (delta + 2.0 * math.pi) % (2.0 * math.pi)
    ccw_m, ccw_1 = norm(tm - t0), norm(t1 - t0)
    sweep = ccw_1 if ccw_m <= ccw_1 else -(2.0 * math.pi - ccw_1)
    pts = [(ux + r * math.cos(t0 + sweep * k / steps), uy + r * math.sin(t0 + sweep * k / steps)) for k in range(steps + 1)]
    pts[0], pts[-1] = a, b
    return list(zip(pts, pts[1:]))


def _zone_touches_pt(z: dict, x: float, y: float) -> bool:
    minx, miny, maxx, maxy = z["bbox"]
    return minx <= x <= maxx and miny <= y <= maxy and _point_in_poly(x, y, z["pts"])


def _zone_touches_pad(z: dict, pad: dict) -> bool:
    if z["layer"] not in pad["layers"]:
        return False
    cx, cy = pad["center"]
    if _zone_touches_pt(z, cx, cy):
        return True
    hx, hy = pad["size"][0] * 0.5, pad["size"][1] * 0.5
    ang = pad["angle_deg"]
    for lx, ly in ((hx, 0.0), (-hx, 0.0), (0.0, hy), (0.0, -hy), (hx, hy), (-hx, hy), (hx, -hy), (-hx, -hy)):
        wx, wy = rg.local_to_world(cx, cy, ang, lx, ly)
        if _zone_touches_pt(z, wx, wy):
            return True
    for vx, vy in z["pts"]:
        if _pad_touches_pt(pad, vx, vy, _CONNECT_TOL):
            return True
    return False


def _zone_touches_via(z: dict, via: dict) -> bool:
    if z["layer"] not in via["layers"]:
        return False
    cx, cy = via["center"]
    if _zone_touches_pt(z, cx, cy):
        return True
    r = via["size"] * 0.5
    for k in range(8):
        th = k * math.pi / 4.0
        if _zone_touches_pt(z, cx + r * math.cos(th), cy + r * math.sin(th)):
            return True
    return False


def _zone_touches_seg(z: dict, seg: dict) -> bool:
    if z["layer"] != seg["layer"]:
        return False
    ax, ay = seg["a"]
    bx, by = seg["b"]
    minx, miny, maxx, maxy = z["bbox"]
    tol = seg["width"] * 0.5 + _CONNECT_TOL
    if max(ax, bx) + tol < minx or min(ax, bx) - tol > maxx or max(ay, by) + tol < miny or min(ay, by) - tol > maxy:
        return False
    for t in (0.0, 0.25, 0.5, 0.75, 1.0):
        px, py = ax + t * (bx - ax), ay + t * (by - ay)
        if _zone_touches_pt(z, px, py):
            return True
    pts = z["pts"]
    p1 = pts[-1]
    for p2 in pts:
        if _dist_seg_seg(seg["a"], seg["b"], p1, p2) <= tol:
            return True
        p1 = p2
    return False


def connected(board, start: str, end: str, net: str, *, build_connectivity: bool = True) -> bool:
    groups = named_pad_groups(board, start, end, net)
    if not isinstance(board, dict):
        if build_connectivity:
            board.BuildConnectivity()
        anchor = groups[start][0]
        reached = {anchor.m_Uuid.AsString()}
        reached.update(item.m_Uuid.AsString() for item in board.GetConnectivity().GetConnectedItems(anchor))
        return all(pad.m_Uuid.AsString() in reached for pad in (*groups[start], *groups[end]))
    net_pads = [p for p in board["pads"] if p["net"] == net]
    net_segs = [s for s in board["segments"] if s["net"] == net]
    for arc in board["arcs"]:
        if arc["net"] == net:
            for ca, cb in _sample_arc(arc["a"], arc["mid"], arc["b"]):
                net_segs.append({"a": ca, "b": cb, "width": arc["width"], "layer": arc["layer"], "net": net})
    net_vias = [v for v in board["vias"] if v["net"] == net]
    net_zones = [z for z in board["zones"] if z["net"] == net]

    n_p, n_s, n_v, n_z = len(net_pads), len(net_segs), len(net_vias), len(net_zones)
    parent = list(range(n_p + n_s + n_v + n_z))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj

    off_s = n_p
    off_v = off_s + n_s
    off_z = off_v + n_v

    for i, p1 in enumerate(net_pads):
        for j in range(i + 1, n_p):
            if _pads_overlap(p1, net_pads[j]):
                union(i, j)
    for i, s1 in enumerate(net_segs):
        for j in range(i + 1, n_s):
            s2 = net_segs[j]
            if s1["layer"] == s2["layer"]:
                if _dist_seg_seg(s1["a"], s1["b"], s2["a"], s2["b"]) <= (s1["width"] + s2["width"]) * 0.5 + _CONNECT_TOL:
                    union(off_s + i, off_s + j)
    for i, seg in enumerate(net_segs):
        for j, via in enumerate(net_vias):
            if seg["layer"] in via["layers"]:
                if _dist_pt_seg(via["center"][0], via["center"][1], seg["a"][0], seg["a"][1], seg["b"][0], seg["b"][1]) <= (via["size"] + seg["width"]) * 0.5 + _CONNECT_TOL:
                    union(off_s + i, off_v + j)
        for j, pad in enumerate(net_pads):
            if seg["layer"] in pad["layers"] and _pad_touches_seg(pad, seg["a"], seg["b"], seg["width"]):
                union(off_s + i, j)
    for i, via in enumerate(net_vias):
        for j, pad in enumerate(net_pads):
            if via["layers"] & pad["layers"] and _pad_touches_pt(pad, via["center"][0], via["center"][1], via["size"] * 0.5 + _CONNECT_TOL):
                union(off_v + i, j)
    for i, z in enumerate(net_zones):
        for j, pad in enumerate(net_pads):
            if _zone_touches_pad(z, pad):
                union(off_z + i, j)
        for j, via in enumerate(net_vias):
            if _zone_touches_via(z, via):
                union(off_z + i, off_v + j)
        for j, seg in enumerate(net_segs):
            if _zone_touches_seg(z, seg):
                union(off_z + i, off_s + j)

    pad_idx = {p["id"]: idx for idx, p in enumerate(net_pads)}
    root_anchor = find(pad_idx[groups[start][0]["id"]])
    return all(find(pad_idx[p["id"]]) == root_anchor for p in (*groups[start], *groups[end]))


def _write_connection_report(board: dict, start: str, end: str, net: str, output: pathlib.Path, centered_exits: bool = False, *, build_connectivity: bool = True) -> None:
    report = {"connected": connected(board, start, end, net, build_connectivity=build_connectivity)}
    if centered_exits:
        from pad_exits import measure
        pads = named_pads(board, start, end, net)
        report["pad_exits"] = measure(board, pads, net, output)
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board")
    parser.add_argument("start", nargs="?")
    parser.add_argument("end", nargs="?")
    parser.add_argument("net", nargs="?")
    parser.add_argument("output", nargs="?", type=pathlib.Path)
    parser.add_argument("--centered-exits", action="store_true")
    parser.add_argument("--batch", type=pathlib.Path, help="JSON list of {start, end, net, output, centered_exits}")
    args = parser.parse_args()
    board = load_board(args.board)
    if args.batch is not None:
        items = json.loads(args.batch.read_text(encoding="utf-8"))
        for entry in items:
            _write_connection_report(
                board,
                entry["start"],
                entry["end"],
                entry["net"],
                pathlib.Path(entry["output"]),
                bool(entry.get("centered_exits")),
                build_connectivity=False,
            )
        return
    if not all((args.start, args.end, args.net, args.output)):
        parser.error("start, end, net, and output are required unless --batch is given")
    _write_connection_report(board, args.start, args.end, args.net, args.output, args.centered_exits)


if __name__ == "__main__":
    main()
