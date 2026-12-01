"""Report through-hole pads that join a copper zone other than through thermal spokes.

The fabricated V2 carrier could barely be soldered by hand: a through-hole pad
tied solid to a plane sinks the iron's heat into it.  This offline report looks
at every plated through-hole pad on every copper layer where a filled zone of
its net reaches it, and gives two things for each: the zone connection the
settings ask for (the pad's own override, else its footprint's, else the
zone's), and the share of copper the zone's SAVED fill puts in a band
BAND_INNER_MM to BAND_OUTER_MM outside the pad's copper.  Spokes leave that
band mostly empty; a solid joint fills it.  A pad is a finding when the fill
touches it and either the setting is solid or the measured share is above
THRESHOLD, so a setting that says thermal never passes a fill that is solid.

Surface-mount pads (the factory reflows them), pads of nets without a zone and
net-tie footprints are counted, not judged.  Vias are not pads.  Custom DRC
rules can also set a zone connection; the measurement sees their effect.

Usage (offline, read-only):
  python3 scripts/kicad_report_thermal_relief.py --board <path>.kicad_pcb
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib

import kicad_rules_geom as geom
import kicad_sexp as sexp

BAND_INNER_MM, BAND_OUTER_MM = 0.15, 0.35
TOUCH_MM = 0.02  # the fill counts as touching the pad when it comes this close to its copper
THRESHOLD = 0.40
THRESHOLD_SOURCE = (
    "Empirical separation between thermal-spoke fills (around 0.14 to 0.23 mm perimeter fraction) and "
    "solid plane connections (above 0.60 mm); 0.40 sits in the gap")

_ZONE_CONNECT_INT = {
    0: "none",
    1: "thermal",
    2: "solid",
    3: "thermal (through-hole only)",
}


def _point_in_poly(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    if n < 3:
        return False
    x1, y1 = poly[-1]
    for x2, y2 in poly:
        if (y1 > y) != (y2 > y):
            x_int = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < x_int:
                inside = not inside
        x1, y1 = x2, y2
    return inside


def _in_any_poly(x: float, y: float, polys: list[tuple[tuple[float, float, float, float], list[tuple[float, float]]]]) -> bool:
    for (minx, miny, maxx, maxy), poly in polys:
        if minx <= x <= maxx and miny <= y <= maxy and _point_in_poly(x, y, poly):
            return True
    return False


def _pad_boundary_radius(shape: str, sx: float, sy: float, theta: float) -> float:
    """Distance from pad center to its copper edge along local angle theta."""
    hx, hy = max(sx * 0.5, 1e-6), max(sy * 0.5, 1e-6)
    c, s = abs(math.cos(theta)), abs(math.sin(theta))
    if shape == "circle":
        return min(hx, hy)
    if shape == "oval":
        return 1.0 / math.hypot(c / hx, s / hy)
    rx = hx / c if c > 1e-9 else float("inf")
    ry = hy / s if s > 1e-9 else float("inf")
    return min(rx, ry)


def _measure_band(
    cx: float,
    cy: float,
    shape: str,
    sx: float,
    sy: float,
    rot_deg: float,
    polys: list[tuple[tuple[float, float, float, float], list[tuple[float, float]]]],
) -> tuple[bool, bool, float]:
    """Sample annular band [BAND_INNER_MM, BAND_OUTER_MM] and TOUCH_MM outside pad copper."""
    rot = math.radians(rot_deg)
    angles = 72
    reaches = False
    touches = False
    band_hits = 0
    band_total = 0
    band_radii = (
        BAND_INNER_MM + 0.25 * (BAND_OUTER_MM - BAND_INNER_MM),
        BAND_INNER_MM + 0.50 * (BAND_OUTER_MM - BAND_INNER_MM),
        BAND_INNER_MM + 0.75 * (BAND_OUTER_MM - BAND_INNER_MM),
        BAND_OUTER_MM,
    )
    for idx in range(angles):
        theta = 2.0 * math.pi * idx / angles
        r0 = _pad_boundary_radius(shape, sx, sy, theta)
        ca, sa = math.cos(theta - rot), math.sin(theta - rot)
        if not touches:
            tx, ty = cx + (r0 + TOUCH_MM) * ca, cy + (r0 + TOUCH_MM) * sa
            if _in_any_poly(tx, ty, polys):
                touches = True
                reaches = True
        for dr in band_radii:
            px, py = cx + (r0 + dr) * ca, cy + (r0 + dr) * sa
            band_total += 1
            if _in_any_poly(px, py, polys):
                band_hits += 1
                reaches = True
    return reaches, touches, (band_hits / band_total if band_total else 0.0)


def _zone_pad_connection(zone) -> str:
    node = sexp.child(zone, "connect_pads")
    if not node or len(node) < 2 or isinstance(node[1], list):
        return "thermal"
    tok = str(node[1])
    if tok == "yes":
        return "solid"
    if tok == "no":
        return "none"
    if tok == "thru_hole_only":
        return "thermal (through-hole only)"
    return "thermal"


def _local_zone_conn(node) -> str | None:
    found = sexp.child(node, "zone_connect")
    if found and len(found) >= 2:
        try:
            return _ZONE_CONNECT_INT.get(int(found[1]))
        except ValueError:
            return None
    return None


def _layer_labels(root) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in sexp.child(root, "layers") or []:
        if isinstance(entry, list) and len(entry) >= 3:
            std = str(entry[1])
            user = str(entry[3]) if len(entry) >= 4 else std
            out[std] = std if user == std else f"{std} ({user})"
    return out


def _zone_filled_polys(zone) -> dict[str, list[tuple[tuple[float, float, float, float], list[tuple[float, float]]]]]:
    by_layer: dict[str, list[tuple[tuple[float, float, float, float], list[tuple[float, float]]]]] = {}
    for fp in sexp.children(zone, "filled_polygon"):
        layer_node = sexp.child(fp, "layer")
        pts_node = sexp.child(fp, "pts")
        if not layer_node or len(layer_node) < 2 or not pts_node:
            continue
        layer = str(layer_node[1])
        pts = [(float(p[1]), float(p[2])) for p in pts_node[1:] if isinstance(p, list) and len(p) >= 3 and p[0] == "xy"]
        if len(pts) < 3:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        by_layer.setdefault(layer, []).append(((min(xs), min(ys), max(xs), max(ys)), pts))
    return by_layer


def _fp_ref(fp) -> str:
    ref = sexp.prop(fp, "Reference")
    if ref is not None:
        return str(ref)
    for item in sexp.children(fp, "fp_text"):
        if len(item) >= 3 and item[1] == "reference":
            return str(item[2])
    return ""


def _pad_copper_layers(pad, all_copper: set[str]) -> set[str]:
    node = sexp.child(pad, "layers")
    if not node:
        return set(all_copper)
    out: set[str] = set()
    for raw in node[1:]:
        nm = str(raw)
        if nm == "*.Cu":
            out.update(all_copper)
        elif nm == "F&B.Cu":
            out.update(("F.Cu", "B.Cu"))
        elif nm.endswith(".Cu"):
            out.add(nm)
    return out


def _pad_drill_size(pad) -> tuple[float, float] | None:
    dr = sexp.child(pad, "drill")
    if not dr or len(dr) < 2:
        return None
    try:
        if str(dr[1]) == "oval" and len(dr) >= 4:
            return float(dr[2]), float(dr[3])
        d = float(dr[1])
        return d, d
    except ValueError:
        return None


def thermal_report(board_path: str | pathlib.Path) -> dict:
    path = pathlib.Path(board_path)
    root = sexp.parse(path.read_text(encoding="utf-8"))
    net_map = geom.board_net_map(root)
    labels = _layer_labels(root)
    copper = set(sexp.copper_layers(root)) or {"F.Cu", "B.Cu"}
    zones_by_net: dict[str, list[dict]] = {}
    for zone in sexp.children(root, "zone"):
        if sexp.child(zone, "keepout") is not None or sexp.child(zone, "teardrop") is not None:
            continue
        polys = _zone_filled_polys(zone)
        if not polys:
            continue
        znet = geom.resolve_item_net(zone, net_map)
        if not znet:
            continue
        name_node = sexp.child(zone, "name")
        uuid_node = sexp.child(zone, "uuid") or sexp.child(zone, "tstamp")
        zname = (str(name_node[1]) if name_node and len(name_node) >= 2 and name_node[1] else
                 (str(uuid_node[1]) if uuid_node and len(uuid_node) >= 2 else ""))
        zones_by_net.setdefault(znet, []).append({
            "name": zname,
            "connection": _zone_pad_connection(zone),
            "polys": polys,
        })

    rows, findings = [], {}
    counts = {"through_hole_pads_checked": 0, "through_hole_pads_net_without_zone": 0,
              "surface_mount_pads": 0, "other_pads": 0, "net_tie_pads": 0}
    for fp in sexp.children(root, "footprint"):
        pads = sexp.children(fp, "pad")
        if sexp.child(fp, "net_tie_pad_groups") is not None:
            counts["net_tie_pads"] += len(pads)
            continue
        ref = _fp_ref(fp)
        fp_conn = _local_zone_conn(fp)
        at = sexp.child(fp, "at") or ["at", "0", "0", "0"]
        fx, fy = float(at[1]), float(at[2])
        frot = float(at[3]) if len(at) >= 4 else 0.0
        for pad in pads:
            raw_type = str(pad[2]) if len(pad) >= 3 else ""
            if raw_type == "smd":
                counts["surface_mount_pads"] += 1
                continue
            if raw_type != "thru_hole":
                counts["other_pads"] += 1
                continue
            net_name = geom.resolve_item_net(pad, net_map)
            zones = zones_by_net.get(net_name, []) if net_name else []
            if not zones:
                counts["through_hole_pads_net_without_zone"] += 1
                continue
            counts["through_hole_pads_checked"] += 1
            pat = sexp.child(pad, "at") or ["at", "0", "0"]
            px, py = float(pat[1]), float(pat[2])
            prot = float(pat[3]) if len(pat) >= 4 else 0.0
            wx, wy = geom.local_to_world(fx, fy, frot, px, py)
            size_node = sexp.child(pad, "size") or ["size", "1", "1"]
            sx, sy = float(size_node[1]), float(size_node[2])
            shape = str(pad[3]) if len(pad) >= 4 else "circle"
            pad_layers = _pad_copper_layers(pad, copper)
            rm_unused = sexp.child(pad, "remove_unused_layers")
            drill_sz = _pad_drill_size(pad)
            pad_conn = _local_zone_conn(pad)
            pad_num = str(pad[1]) if len(pad) >= 2 else ""
            for zone in zones:
                for layer, polys in zone["polys"].items():
                    if layer not in copper or layer not in pad_layers:
                        continue
                    use_shape, use_sx, use_sy = shape, sx, sy
                    if layer not in ("F.Cu", "B.Cu") and rm_unused is not None and drill_sz is not None:
                        use_shape, use_sx, use_sy = "circle", drill_sz[0], drill_sz[1]
                    reaches, touches, share = _measure_band(wx, wy, use_shape, use_sx, use_sy, prot, polys)
                    if not reaches:
                        continue
                    if pad_conn is not None:
                        connection, source = pad_conn, "pad"
                    elif fp_conn is not None:
                        connection, source = fp_conn, "footprint"
                    else:
                        connection, source = zone["connection"], "zone"
                    row = {
                        "ref": ref, "pad": pad_num, "net": net_name,
                        "x_mm": round(wx, 3), "y_mm": round(wy, 3),
                        "layer": labels.get(layer, layer), "zone": zone["name"],
                        "connection": connection,
                        "connection_from": source, "fill_touches_pad": touches, "band_share": round(share, 3),
                    }
                    reasons = []
                    if touches and connection == "solid":
                        reasons.append("the setting is solid")
                    if touches and share > THRESHOLD:
                        reasons.append(f"the saved fill covers {share:.0%} of the band, above {THRESHOLD:.0%}")
                    row["finding"] = bool(reasons)
                    rows.append(row)
                    if reasons:
                        key = (row["ref"], row["pad"], row["x_mm"], row["y_mm"])
                        found = findings.setdefault(key, {k: row[k] for k in ("ref", "pad", "net", "x_mm", "y_mm")}
                                                    | {"layers": []})
                        found["layers"].append({"layer": row["layer"], "connection": row["connection"],
                                                "band_share": row["band_share"], "reasons": reasons})
    return {
        "board": str(path),
        "band_mm": [BAND_INNER_MM, BAND_OUTER_MM],
        "threshold": THRESHOLD,
        "threshold_source": THRESHOLD_SOURCE,
        **counts,
        "rows": rows,
        "findings": list(findings.values()),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", required=True)
    ap.add_argument("--json")
    a = ap.parse_args()
    rep = thermal_report(a.board)
    print(f"board: {rep['board']}")
    print(f"through-hole pads on a zone's net: {rep['through_hole_pads_checked']}  "
          f"without a zone: {rep['through_hole_pads_net_without_zone']}  surface-mount (not judged): "
          f"{rep['surface_mount_pads']}  net tie: {rep['net_tie_pads']}  other: {rep['other_pads']}")
    print(f"copper share of the band {BAND_INNER_MM} to {BAND_OUTER_MM} mm outside each pad, saved fill; "
          f"finding above {THRESHOLD:.0%} ({THRESHOLD_SOURCE})")
    for r in rep["rows"]:
        print(f"  {r['ref']}.{r['pad']} ({r['x_mm']}, {r['y_mm']}) {r['net']} {r['layer']}: "
              f"{r['connection']} from {r['connection_from']}, touches={r['fill_touches_pad']}, "
              f"share {r['band_share']:.3f}{'  FINDING' if r['finding'] else ''}")
    print(f"through-hole pads joined to a zone other than by spokes: {len(rep['findings'])}")
    for f in rep["findings"]:
        for at in f["layers"]:
            print(f"  {f['ref']}.{f['pad']} ({f['x_mm']}, {f['y_mm']}) {at['layer']}: {'; '.join(at['reasons'])}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(rep, fh, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
