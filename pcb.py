#!/usr/bin/env python3
"""Deterministic KiCad 11 .kicad_pcb emitter, S-expr AST, occupied-box auto-placer, DRC, and 3D/2D renderer."""
from __future__ import annotations

import argparse
import copy
import json
import math
import pathlib
import re
import sys
import time
import uuid

REPO = pathlib.Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import kicad_lib

_PCB_HEADER = """(kicad_pcb
\t(version 20261025)
\t(generator "pcb.py")
\t(generator_version "10.99")
\t(general
\t\t(thickness 1.6)
\t\t(legacy_teardrops no)
\t)
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(9 "F.Adhes" user "F.Adhesive")
\t\t(11 "B.Adhes" user "B.Adhesive")
\t\t(13 "F.Paste" user)
\t\t(15 "B.Paste" user)
\t\t(5 "F.SilkS" user "F.Silkscreen")
\t\t(7 "B.SilkS" user "B.Silkscreen")
\t\t(1 "F.Mask" user)
\t\t(3 "B.Mask" user)
\t\t(25 "Edge.Cuts" user)
\t\t(27 "Margin" user)
\t\t(31 "F.CrtYd" user "F.Courtyard")
\t\t(29 "B.CrtYd" user "B.Courtyard")
\t\t(35 "F.Fab" user)
\t\t(33 "B.Fab" user)
\t)
\t(setup
\t\t(pad_to_mask_clearance 0)
\t\t(allow_soldermask_bridges_in_footprints no)
\t\t(pcbplotparams
\t\t\t(layerselection 0x00000000_00000000_55555555_5755f5ff)
\t\t\t(outputformat 1)
\t\t)
\t)
"""
_EDGE_TYPES = {t: m["edge"] for t, m in kicad_lib.PART_TYPES.items() if m.get("edge")}
_CONNECTOR_TYPES = frozenset(t for t, m in kicad_lib.PART_TYPES.items() if m.get("connector"))
_ACTIVE_TYPES = frozenset(t for t, m in kicad_lib.PART_TYPES.items() if m.get("active"))
_AXIS_ANGLE = {"+X": 0.0, "-Y": 90.0, "-X": 180.0, "+Y": 270.0}
_EDGE_ANGLE = {"right": 0.0, "top": 90.0, "left": 180.0, "bottom": 270.0}
_HOLE_SPECS = kicad_lib.HOLE_SPECS
_quote = kicad_lib._quote
_unquote = kicad_lib._unquote
parse_sexp = kicad_lib.parse_sexp
dump_sexp = kicad_lib.dump_sexp


def _child(node: list, tag: str) -> list | None:
    for c in node[1:]:
        if isinstance(c, list) and c and c[0] == tag:
            return c
    return None


def _children(node: list, tag: str) -> list[list]:
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == tag]


def _layer(node: list) -> str:
    lay = _child(node, "layer")
    return _unquote(lay[1]) if lay and len(lay) >= 2 else ""


# ---------------------------------------------------------------------------
# Geometry: exact bbox (incl. fp_arc), rotated bbox, connector mating axis
# ---------------------------------------------------------------------------
def _arc_bbox(sx: float, sy: float, mx: float, my: float, ex: float, ey: float) -> tuple[list[float], list[float]]:
    xs, ys = [sx, mx, ex], [sy, my, ey]
    d = 2.0 * (sx * (my - ey) + mx * (ey - sy) + ex * (sy - my))
    if abs(d) < 1e-9:
        return xs, ys
    s2, m2, e2 = sx * sx + sy * sy, mx * mx + my * my, ex * ex + ey * ey
    cx = (s2 * (my - ey) + m2 * (ey - sy) + e2 * (sy - my)) / d
    cy = (s2 * (ex - mx) + m2 * (sx - ex) + e2 * (mx - sx)) / d
    r = math.hypot(sx - cx, sy - cy)
    a0 = math.atan2(sy - cy, sx - cx) % (2.0 * math.pi)
    am = math.atan2(my - cy, mx - cx) % (2.0 * math.pi)
    a1 = math.atan2(ey - cy, ex - cx) % (2.0 * math.pi)
    ccw_m = (am - a0) % (2.0 * math.pi)
    ccw_1 = (a1 - a0) % (2.0 * math.pi)
    is_ccw = ccw_m < ccw_1
    for ang, px, py in ((0.0, cx + r, cy), (math.pi / 2.0, cx, cy + r), (math.pi, cx - r, cy), (1.5 * math.pi, cx, cy - r)):
        da = (ang - a0) % (2.0 * math.pi)
        if (da <= ccw_1) if is_ccw else (da >= ccw_1):
            xs.append(px)
            ys.append(py)
    return xs, ys


def _fp_bbox(mod_or_text: str | list, layers: tuple[str, ...] = ("F.CrtYd", "B.CrtYd")) -> tuple[float, float, float, float] | None:
    ast = parse_sexp(mod_or_text) if isinstance(mod_or_text, str) else mod_or_text
    xs: list[float] = []
    ys: list[float] = []
    for n in ast[1:]:
        if not isinstance(n, list) or not n or _layer(n) not in layers:
            continue
        tag = n[0]
        if tag == "fp_circle":
            cm = _child(n, "center")
            if not cm or len(cm) < 3:
                continue
            cx, cy = float(cm[1]), float(cm[2])
            if (rm := _child(n, "radius")) and len(rm) >= 2:
                r = float(rm[1])
            elif (em := _child(n, "end")) and len(em) >= 3:
                r = math.hypot(float(em[1]) - cx, float(em[2]) - cy)
            else:
                continue
            xs += [cx - r, cx + r]
            ys += [cy - r, cy + r]
        elif tag == "fp_arc":
            st, md, en = _child(n, "start"), _child(n, "mid"), _child(n, "end")
            if st and md and en and len(st) >= 3 and len(md) >= 3 and len(en) >= 3:
                ax, ay = _arc_bbox(float(st[1]), float(st[2]), float(md[1]), float(md[2]), float(en[1]), float(en[2]))
                xs += ax
                ys += ay
        elif tag in ("fp_rect", "fp_line", "fp_poly"):
            for pt_tag in ("start", "end"):
                if (pt := _child(n, pt_tag)) and len(pt) >= 3:
                    xs.append(float(pt[1]))
                    ys.append(float(pt[2]))
            if pts := _child(n, "pts"):
                for xy in _children(pts, "xy"):
                    if len(xy) >= 3:
                        xs.append(float(xy[1]))
                        ys.append(float(xy[2]))
    if xs and ys:
        return (min(xs), min(ys), max(xs), max(ys))
    if layers != ("F.CrtYd", "B.CrtYd"):
        return None
    for pad in _children(ast, "pad"):
        at, sz = _child(pad, "at"), _child(pad, "size")
        if not at or len(at) < 3:
            continue
        cx, cy = float(at[1]), float(at[2])
        prot = math.radians(float(at[3])) if len(at) >= 4 else 0.0
        w = float(sz[1]) if sz and len(sz) >= 3 else 1.6
        h = float(sz[2]) if sz and len(sz) >= 3 else 1.6
        ca, sa = abs(math.cos(prot)), abs(math.sin(prot))
        hw, hh = (w * ca + h * sa) / 2.0, (w * sa + h * ca) / 2.0
        xs += [cx - hw, cx + hw]
        ys += [cy - hh, cy + hh]
    if not xs or not ys:
        raise ValueError("footprint has no courtyard or pad geometry")
    return (min(xs), min(ys), max(xs), max(ys))


def _local_outward_axis(ast: list) -> str | None:
    fab = _fp_bbox(ast, layers=("F.Fab",))
    if not fab:
        return None
    pxs, pys = [], []
    for pad in _children(ast, "pad"):
        if len(pad) < 2 or not _unquote(pad[1]):
            continue
        if (at := _child(pad, "at")) and len(at) >= 3:
            pxs.append(float(at[1]))
            pys.append(float(at[2]))
    if not pxs:
        return None
    overhangs = {
        "+X": fab[2] - max(pxs),
        "-X": min(pxs) - fab[0],
        "+Y": fab[3] - max(pys),
        "-Y": min(pys) - fab[1],
    }
    axis, best = max(overhangs.items(), key=lambda kv: kv[1])
    return axis if best > 1.0 else None


def rot_bbox(bbox: tuple[float, float, float, float], rot_deg: float) -> tuple[float, float, float, float]:
    """Axis-aligned bbox of local bbox rotated CCW by rot_deg in KiCad 11 Y-down coords."""
    x0, y0, x1, y1 = bbox
    a = math.radians(float(rot_deg))
    ca, sa = math.cos(a), math.sin(a)
    pts = [(x * ca + y * sa, -x * sa + y * ca) for x in (x0, x1) for y in (y0, y1)]
    return (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))


# ---------------------------------------------------------------------------
# Design loader
# ---------------------------------------------------------------------------
def _resolve_mod_path(project_dir: pathlib.Path, fp_ref: str, idx: kicad_lib.KiCadIndex) -> pathlib.Path | None:
    if fp_ref in idx.fps:
        return idx.fps[fp_ref]
    name = fp_ref.split(":", 1)[-1]
    local = project_dir / "board" / "local.pretty" / f"{name}.kicad_mod"
    return local if local.is_file() else None


def load_design(project_dir: pathlib.Path, idx: kicad_lib.KiCadIndex | None = None) -> tuple[dict, list[dict]]:
    import custom_fp

    idx = idx or kicad_lib.index()
    custom_fp.ensure_pcb_features(project_dir)
    circuit, _, ref_to_part = kicad_lib.load_project_refs(project_dir)
    items, errs = [], []
    for ref, cspec in (circuit.get("parts") or {}).items():
        pinfo = ref_to_part.get(ref)
        if not pinfo:
            errs.append(f"{ref}: missing from parts.json")
            continue
        if str(pinfo.get("supplier") or "").lower() == "module":
            continue
        fp_ref = pinfo.get("footprint")
        if not fp_ref:
            errs.append(f"{ref} ({pinfo.get('mpn', '?')}): missing footprint")
            continue
        mod_path = _resolve_mod_path(project_dir, fp_ref, idx)
        if not mod_path:
            errs.append(f"{ref}: footprint file not found for {fp_ref}")
            continue
        cpins = cspec.get("pins") or {}
        mod_text = mod_path.read_text(encoding="utf-8", errors="ignore")
        mod_ast = parse_sexp(mod_text)
        try:
            pmap = kicad_lib.validate_pin_map(
                pinfo.get("pin_map"),
                kicad_lib.extract_ast_pads(mod_ast),
                list(cpins.keys()),
                label=f"{ref} ({pinfo.get('mpn', '?')})",
            )
        except ValueError as exc:
            errs.append(str(exc))
            continue
        bbox = _fp_bbox(mod_ast)
        assert bbox is not None
        pad_to_net = {pmap[pin]: str(net) for pin, net in cpins.items()}
        val = str(cspec.get("value") or cspec.get("part") or pinfo.get("mpn") or ref)
        items.append({
            "ref": ref, "type": str(cspec.get("type") or ""), "value": val,
            "fp_ref": fp_ref, "mod_ast": mod_ast,
            "bbox": bbox, "w": round(bbox[2] - bbox[0], 2), "h": round(bbox[3] - bbox[1], 2),
            "outward_axis": _local_outward_axis(mod_ast),
            "pad_to_net": pad_to_net,
            "nets": {n for n in pad_to_net.values() if not kicad_lib.is_gnd(n)},
        })
    if errs:
        raise ValueError("Cannot emit PCB; unhydrated parts:\n  - " + "\n  - ".join(errs))
    return circuit, items


# ---------------------------------------------------------------------------
# Occupied-Box Placer
# ---------------------------------------------------------------------------
def _overlaps(box: tuple[float, float, float, float], boxes: list[tuple[str, float, float, float, float]], gap: float = 0.0) -> bool:
    ax0, ay0, ax1, ay1 = box[0] - gap, box[1] - gap, box[2] + gap, box[3] + gap
    return any(ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0 for _, bx0, by0, bx1, by1 in boxes)


def _in_board(box: tuple[float, float, float, float], W: float, H: float, margin: float = 0.5) -> bool:
    return box[0] >= margin - 1e-6 and box[1] >= margin - 1e-6 and box[2] <= W - margin + 1e-6 and box[3] <= H - margin + 1e-6


def _extract_locked_overrides(overrides: dict | None) -> dict[str, dict]:
    if not overrides:
        return {}
    locked: dict[str, dict] = {}
    for ref, ov in (overrides.get("overrides") or {}).items():
        if ref != "board" and isinstance(ov, dict):
            locked[ref] = ov
    for ref, ov in (overrides.get("parts") or {}).items():
        if ref in locked or not isinstance(ov, dict):
            continue
        auto = ov.get("_auto")
        if auto is None:
            locked[ref] = ov
        elif isinstance(auto, list) and len(auto) == 3:
            cur = [round(float(ov.get("x", 0.0)), 3), round(float(ov.get("y", 0.0)), 3), round(float(ov.get("rot", 0.0)), 3)]
            if cur != [round(float(v), 3) for v in auto]:
                locked[ref] = ov
    return locked


def _edge_rot(it: dict, side: str) -> float:
    axis = it.get("outward_axis")
    if axis and ("Horizontal" in it["fp_ref"] or it["type"] in _CONNECTOR_TYPES):
        return (_EDGE_ANGLE[side] - _AXIS_ANGLE[axis]) % 360.0
    if it["type"] == "header" and side in ("top", "bottom") and it["h"] > it["w"]:
        return 90.0
    return 0.0


def _hole_boxes(W: float, H: float, holes: str, hole_bbox: tuple[float, float, float, float] | None) -> list[tuple[str, float, float, float, float]]:
    if holes == "none":
        return []
    _, inset, nom = _HOLE_SPECS.get(holes, _HOLE_SPECS["4xM3"])
    hx0, hy0, hx1, hy1 = hole_bbox or nom
    coords = ((inset, inset), (W - inset, inset), (inset, H - inset), (W - inset, H - inset))
    return [(f"H{i}", cx + hx0, cy + hy0, cx + hx1, cy + hy1) for i, (cx, cy) in enumerate(coords, 1)]


def _place_on_edge(
    it: dict, side: str, W: float, H: float, boxes: list[tuple[str, float, float, float, float]], gap: float, edge_m: float = 0.8
) -> tuple[float, float, float, tuple[float, float, float, float]] | None:
    prim = _edge_rot(it, side)
    rots = [prim] + ([90.0 if prim == 0.0 else 0.0] if it["type"] == "header" else [])
    for rot in rots:
        rb = rot_bbox(it["bbox"], rot)
        rw, rh = rb[2] - rb[0], rb[3] - rb[1]
        if side in ("top", "bottom"):
            if rw > W - 2 * edge_m + 1e-6 or rh > H - 2 * edge_m + 1e-6:
                continue
            by0 = edge_m if side == "top" else (H - edge_m - rh)
            xs = [edge_m + i for i in range(0, int(math.floor(W - 2 * edge_m - rw)) + 1)]
            if not xs or abs(xs[-1] - (W - edge_m - rw)) > 0.05:
                xs.append(W - edge_m - rw)
            mid_x = (W - rw) / 2.0
            xs.append(mid_x)
            xs.sort(key=lambda x: abs(x - mid_x))
            for bx0 in xs:
                cand = (bx0, by0, bx0 + rw, by0 + rh)
                if _in_board(cand, W, H, edge_m) and not _overlaps(cand, boxes, gap):
                    return round(bx0 - rb[0], 2), round(by0 - rb[1], 2), rot, cand
        else:
            if rw > W - 2 * edge_m + 1e-6 or rh > H - 2 * edge_m + 1e-6:
                continue
            bx0 = edge_m if side == "left" else (W - edge_m - rw)
            ys = [edge_m + i for i in range(0, int(math.floor(H - 2 * edge_m - rh)) + 1)]
            if not ys or abs(ys[-1] - (H - edge_m - rh)) > 0.05:
                ys.append(H - edge_m - rh)
            mid_y = (H - rh) / 2.0
            ys.append(mid_y)
            ys.sort(key=lambda y: abs(y - mid_y))
            for by0 in ys:
                cand = (bx0, by0, bx0 + rw, by0 + rh)
                if _in_board(cand, W, H, edge_m) and not _overlaps(cand, boxes, gap):
                    return round(bx0 - rb[0], 2), round(by0 - rb[1], 2), rot, cand
    return None


def _place_interior(
    it: dict, tx: float, ty: float, W: float, H: float, boxes: list[tuple[str, float, float, float, float]], gap: float, margin: float = 0.8
) -> tuple[float, float, float, tuple[float, float, float, float]] | None:
    aspect = max(it["w"], it["h"]) / max(0.1, min(it["w"], it["h"]))
    rots = (0.0, 90.0) if (aspect >= 1.4 or it["type"] == "header") else (0.0,)
    best = None
    for rot in rots:
        rb = rot_bbox(it["bbox"], rot)
        rw, rh = rb[2] - rb[0], rb[3] - rb[1]
        if rw > W - 2 * margin + 1e-6 or rh > H - 2 * margin + 1e-6:
            continue
        x_lo, x_hi = margin, W - margin - rw
        y_lo, y_hi = margin, H - margin - rh
        xs = {round(max(x_lo, min(x_hi, v)), 3) for v in (x_lo, x_hi, tx - rw / 2.0)}
        ys = {round(max(y_lo, min(y_hi, v)), 3) for v in (y_lo, y_hi, ty - rh / 2.0)}
        for _, ox0, oy0, ox1, oy1 in boxes:
            for v in (ox1 + gap, ox0 - rw - gap):
                if x_lo - 1e-6 <= v <= x_hi + 1e-6:
                    xs.add(round(max(x_lo, min(x_hi, v)), 3))
            for v in (oy1 + gap, oy0 - rh - gap):
                if y_lo - 1e-6 <= v <= y_hi + 1e-6:
                    ys.add(round(max(y_lo, min(y_hi, v)), 3))
        for bx0 in xs:
            for by0 in ys:
                cand = (bx0, by0, bx0 + rw, by0 + rh)
                if not _overlaps(cand, boxes, gap):
                    score = math.hypot((bx0 + rw / 2.0) - tx, (by0 + rh / 2.0) - ty) + 0.02 * (bx0 + by0) + (0.05 if rot != 0.0 else 0.0)
                    if best is None or score < best[0]:
                        best = (score, round(bx0 - rb[0], 2), round(by0 - rb[1], 2), rot, cand)
    if best is None:
        # Coarse 2mm grid fallback for crowded boards
        for rot in rots:
            rb = rot_bbox(it["bbox"], rot)
            rw, rh = rb[2] - rb[0], rb[3] - rb[1]
            if rw > W - 2 * margin + 1e-6 or rh > H - 2 * margin + 1e-6:
                continue
            bx0 = margin
            while bx0 <= W - margin - rw + 1e-6:
                by0 = margin
                while by0 <= H - margin - rh + 1e-6:
                    cand = (bx0, by0, bx0 + rw, by0 + rh)
                    if not _overlaps(cand, boxes, gap):
                        score = math.hypot((bx0 + rw / 2.0) - tx, (by0 + rh / 2.0) - ty) + (0.05 if rot != 0.0 else 0.0)
                        if best is None or score < best[0]:
                            best = (score, round(bx0 - rb[0], 2), round(by0 - rb[1], 2), rot, cand)
                    by0 += 2.0
                bx0 += 2.0
    return (best[1], best[2], best[3], best[4]) if best else None


def _detect_carrier_pairs(items: list[dict], board_cfg: dict) -> list[tuple[str, str, float]]:
    by_ref = {it["ref"]: it for it in items}
    pairs: list[tuple[str, str, float]] = []
    used: set[str] = set()
    for entry in board_cfg.get("carrier_pairs") or []:
        refs = entry.get("refs") if isinstance(entry, dict) else None
        if isinstance(refs, list) and len(refs) == 2 and refs[0] in by_ref and refs[1] in by_ref:
            pairs.append((refs[0], refs[1], float(entry.get("spacing_mm", 15.24))))
            used.update(refs)
    for n_pins in ("20", "24"):
        cands = sorted(
            it["ref"] for it in items
            if it["ref"] not in used and re.search(rf"1x{n_pins}_P2\.54mm_Vertical", str(it.get("fp_ref") or ""))
        )
        if len(cands) == 2:
            pairs.append((cands[0], cands[1], 15.24))
            used.update(cands)
    return pairs


def auto_place(
    items: list[dict],
    board_cfg: dict,
    overrides: dict | None = None,
    hole_bbox: tuple[float, float, float, float] | None = None,
) -> tuple[dict, dict[str, dict]]:
    total_area = sum(max(4.0, it["w"] + 2.0) * max(4.0, it["h"] + 2.0) for it in items)
    auto_w = max(50.0, math.ceil(math.sqrt(total_area * 2.6) / 5.0) * 5.0)
    fixed_w = "width_mm" in board_cfg
    fixed_h = "height_mm" in board_cfg
    max_w = float(board_cfg["max_width_mm"]) if board_cfg.get("max_width_mm") else None
    max_h = float(board_cfg["max_height_mm"]) if board_cfg.get("max_height_mm") else None
    W = float(board_cfg["width_mm"]) if fixed_w else (min(auto_w, max_w) if max_w is not None else auto_w)
    auto_h = max(40.0, math.ceil((total_area * 2.6 / max(W, 20.0)) / 5.0) * 5.0)
    H = float(board_cfg["height_mm"]) if fixed_h else (min(auto_h, max_h) if max_h is not None else auto_h)
    holes = str(board_cfg.get("holes") or "4xM3")

    explicit_edges: dict[str, str] = {}
    for side, refs in (board_cfg.get("edges") or {}).items():
        for r in refs:
            explicit_edges[r] = side
    locked = _extract_locked_overrides(overrides)
    carrier_pairs = _detect_carrier_pairs(items, board_cfg)
    paired_refs = {r for r1, r2, _ in carrier_pairs if r1 not in locked and r2 not in locked for r in (r1, r2)}

    edge_items: list[tuple[dict, str]] = []
    interior_items: list[dict] = []
    region_hints: dict[str, str] = {}
    lr_toggle = 0
    for it in items:
        if it["ref"] in locked or it["ref"] in paired_refs:
            continue
        side = explicit_edges.get(it["ref"]) or _EDGE_TYPES.get(it["type"])
        if side == "left" and it["ref"] not in explicit_edges:
            side = "left" if lr_toggle % 2 == 0 else "right"
            lr_toggle += 1
        is_edge_mech = (it["type"] in _CONNECTOR_TYPES) or ("Horizontal" in it["fp_ref"])
        if side in _EDGE_ANGLE and is_edge_mech:
            edge_items.append((it, side))
        else:
            interior_items.append(it)
            if side in _EDGE_ANGLE:
                region_hints[it["ref"]] = side
    region_groups: dict[str, list[str]] = {}
    for ref, side in sorted(region_hints.items()):
        region_groups.setdefault(side, []).append(ref)

    placed: dict[str, dict] = {}
    boxes: list[tuple[str, float, float, float, float]] = []
    gap_scale = 1.0
    for _step in range(40):
        placed = {}
        boxes = _hole_boxes(W, H, holes, hole_bbox)
        by_ref = {it["ref"]: it for it in items}
        # Seed locked overrides (supporting partial-field patches against prior placement)
        prev_parts = (overrides or {}).get("parts") or {}
        for ref, ov in locked.items():
            if ref not in by_ref:
                continue
            it = by_ref[ref]
            prev = prev_parts.get(ref) if isinstance(prev_parts.get(ref), dict) else {}
            if "x" not in ov and "x" not in prev or "y" not in ov and "y" not in prev:
                continue
            x = float(ov["x"] if "x" in ov else prev["x"])
            y = float(ov["y"] if "y" in ov else prev["y"])
            rot = float(ov["rot"] if "rot" in ov else prev.get("rot", 0.0))
            rb = rot_bbox(it["bbox"], rot)
            placed[ref] = {"x": round(x, 2), "y": round(y, 2), "rot": rot, "w": round(rb[2] - rb[0], 2), "h": round(rb[3] - rb[1], 2), "fp": it["fp_ref"]}
            boxes.append((ref, x + rb[0], y + rb[1], x + rb[2], y + rb[3]))

        failed: list[str] = []
        # 1. Edge pass (largest edge parts first)
        for it, side in sorted(edge_items, key=lambda pair: (-pair[0]["w"] * pair[0]["h"], pair[0]["ref"])):
            res = _place_on_edge(it, side, W, H, boxes, gap=0.5)
            if not res:
                failed.append(it["ref"])
                continue
            x, y, rot, box = res
            placed[it["ref"]] = {"x": x, "y": y, "rot": rot, "w": round(box[2] - box[0], 2), "h": round(box[3] - box[1], 2), "fp": it["fp_ref"], "_auto": [x, y, rot]}
            boxes.append((it["ref"], *box))

        # 1b. Rigid coupled dual-header carrier pass (exact 15.24mm row spacing for Daisy Seed / Teensy 4.1)
        for r1, r2, spacing in carrier_pairs:
            if r1 in locked or r2 in locked or failed:
                continue
            it1, it2 = by_ref[r1], by_ref[r2]
            b1, b2 = it1["bbox"], it2["bbox"]
            comb_bbox = (min(b1[0], spacing + b2[0]), min(b1[1], b2[1]), max(b1[2], spacing + b2[2]), max(b1[3], b2[3]))
            synth = {"ref": f"CARRIER:{r1}_{r2}", "type": "header", "bbox": comb_bbox, "w": comb_bbox[2] - comb_bbox[0], "h": comb_bbox[3] - comb_bbox[1]}
            res = _place_interior(synth, W * 0.5, H * 0.5, W, H, boxes, gap=2.5 * gap_scale)
            if not res:
                failed.extend([r1, r2])
                break
            x1, y1, rot, comb_box = res
            ca, sa = math.cos(math.radians(rot)), math.sin(math.radians(rot))
            x2 = round(x1 + spacing * ca, 2)
            y2 = round(y1 - spacing * sa, 2)
            rb1, rb2 = rot_bbox(b1, rot), rot_bbox(b2, rot)
            placed[r1] = {"x": x1, "y": y1, "rot": rot, "w": round(rb1[2] - rb1[0], 2), "h": round(rb1[3] - rb1[1], 2), "fp": it1["fp_ref"], "_auto": [x1, y1, rot]}
            placed[r2] = {"x": x2, "y": y2, "rot": rot, "w": round(rb2[2] - rb2[0], 2), "h": round(rb2[3] - rb2[1], 2), "fp": it2["fp_ref"], "_auto": [x2, y2, rot]}
            boxes.append((f"CARRIER:{r1}_{r2}", *comb_box))

        # 2. Interior net-affinity pass (2.5mm fanout channel around active ICs/headers, 1.2mm around passives)
        remaining = list(interior_items)
        placed_centers: dict[str, tuple[float, float, set[str]]] = {
            r: ((b[1] + b[3]) / 2.0, (b[2] + b[4]) / 2.0, by_ref[r]["nets"])
            for b in boxes if (r := b[0]) in by_ref
        }
        while remaining and not failed:
            def _prio(it: dict) -> tuple:
                r_rank = 0 if it["ref"] in region_hints else (1 if it["type"] in _ACTIVE_TYPES else 2)
                shared = sum(len(it["nets"] & cn) for _, _, cn in placed_centers.values()) if it["nets"] else 0
                return (r_rank, -shared if r_rank == 1 else 0, -it["w"] * it["h"], it["ref"])
            remaining.sort(key=_prio)
            it = remaining.pop(0)
            if (rside := region_hints.get(it["ref"])):
                grp = region_groups[rside]
                frac = (grp.index(it["ref"]) + 1) / (len(grp) + 1)
                if rside == "top":
                    tx, ty = W * frac, H * 0.20
                elif rside == "bottom":
                    tx, ty = W * frac, H * 0.80
                elif rside == "left":
                    tx, ty = W * 0.20, H * frac
                else:
                    tx, ty = W * 0.80, H * frac
                igap = 1.5 * gap_scale
            else:
                nbrs = [(cx, cy) for cx, cy, cn in placed_centers.values() if it["nets"] & cn]
                tx = sum(p[0] for p in nbrs) / len(nbrs) if nbrs else W * 0.5
                ty = sum(p[1] for p in nbrs) / len(nbrs) if nbrs else H * 0.5
                igap = (2.5 if it["type"] in _ACTIVE_TYPES else 1.2) * gap_scale
            res = _place_interior(it, tx, ty, W, H, boxes, gap=igap)
            if not res:
                failed.append(it["ref"])
                break
            x, y, rot, box = res
            placed[it["ref"]] = {"x": x, "y": y, "rot": rot, "w": round(box[2] - box[0], 2), "h": round(box[3] - box[1], 2), "fp": it["fp_ref"], "_auto": [x, y, rot]}
            boxes.append((it["ref"], *box))
            placed_centers[it["ref"]] = ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0, it["nets"])

        if not failed:
            break
        can_grow_w = not fixed_w and (max_w is None or W < max_w - 1e-6)
        can_grow_h = not fixed_h and (max_h is None or H < max_h - 1e-6)
        if not can_grow_w and not can_grow_h:
            if gap_scale > 0.5:
                gap_scale = 0.4
                continue
            raise ValueError(f"auto_place: cannot fit {failed} inside fixed/envelope {W}x{H}mm board without courtyard overlap")
        if can_grow_w and (not can_grow_h or W <= H):
            W = min(max_w, W + 5.0) if max_w is not None else W + 5.0
        else:
            H = min(max_h, H + 5.0) if max_h is not None else H + 5.0
    else:
        raise ValueError(f"auto_place: failed to pack board after expansion ({W}x{H}mm)")

    # Unconditional courtyard overlap & bounds invariant (NEVER skipped, even with overrides!)
    final_boxes = _hole_boxes(W, H, holes, hole_bbox)
    for it in items:
        p = placed[it["ref"]]
        rb = rot_bbox(it["bbox"], p["rot"])
        b = (p["x"] + rb[0], p["y"] + rb[1], p["x"] + rb[2], p["y"] + rb[3])
        if not _in_board(b, W, H, margin=0.0):
            raise ValueError(f"auto_place: {it['ref']} out of board bounds {b} vs {W}x{H}mm")
        final_boxes.append((it["ref"], *b))
    for i, (r1, ax0, ay0, ax1, ay1) in enumerate(final_boxes):
        for r2, bx0, by0, bx1, by1 in final_boxes[i + 1 :]:
            if ax0 < bx1 - 1e-4 and ax1 > bx0 + 1e-4 and ay0 < by1 - 1e-4 and ay1 > by0 + 1e-4:
                raise ValueError(f"auto_place courtyard overlap between {r1} and {r2}")

    for r1, r2, spacing in carrier_pairs:
        p1, p2 = placed[r1], placed[r2]
        if p1["rot"] % 360.0 != p2["rot"] % 360.0:
            raise ValueError(f"auto_place carrier pair ({r1}, {r2}) rotations differ: {p1['rot']} vs {p2['rot']}")
        dx, dy = abs(p2["x"] - p1["x"]), abs(p2["y"] - p1["y"])
        r_mod = p1["rot"] % 180.0
        ok_sp = (abs(dx - spacing) <= 0.05 and dy <= 0.05) if r_mod == 0.0 else (abs(dy - spacing) <= 0.05 and dx <= 0.05)
        if not ok_sp:
            raise ValueError(f"auto_place carrier pair ({r1}, {r2}) spacing mismatch: dx={dx:.2f} dy={dy:.2f} (need {spacing:.2f}mm)")

    meta_out: dict = {"width_mm": W, "height_mm": H, "holes": holes}
    if carrier_pairs:
        meta_out["carrier_pairs"] = [{"refs": [r1, r2], "spacing_mm": sp} for r1, r2, sp in carrier_pairs]
    return meta_out, placed


# ---------------------------------------------------------------------------
# AST Footprint Embedder & PCB Emitter
# ---------------------------------------------------------------------------
def _regen_uuids(node: list) -> None:
    for i, c in enumerate(node):
        if isinstance(c, list):
            if c and c[0] == "uuid" and len(c) >= 2:
                c[1] = _quote(str(uuid.uuid4()))
            else:
                _regen_uuids(c)


def _embed_fp(
    mod_ast: list,
    fp_ref: str,
    ref: str,
    val: str,
    x: float,
    y: float,
    rot: float,
    pad_to_net: dict[str, str],
) -> str:
    node = copy.deepcopy(mod_ast)
    node[1] = _quote(fp_ref)
    drop = {"version", "generator", "generator_version", "uuid", "at", "transform"}
    node[2:] = [c for c in node[2:] if not (isinstance(c, list) and c and c[0] in drop)]
    _regen_uuids(node)

    # Ensure (layer ...) exists and insert one (uuid ...) + (transform ...) right after it
    lay_idx = next((i for i, c in enumerate(node) if isinstance(c, list) and c and c[0] == "layer"), None)
    if lay_idx is None:
        node.insert(2, ["layer", '"F.Cu"'])
        lay_idx = 2
    node.insert(lay_idx + 1, ["uuid", _quote(str(uuid.uuid4()))])
    node.insert(lay_idx + 2, ["transform", ["translate", f"{x:.3f}", f"{y:.3f}"], ["rotate", f"{rot:.1f}"], ["scale", "1", "1"]])

    # Update Reference / Value properties (and legacy fp_text if present)
    for prop in _children(node, "property"):
        if len(prop) >= 3:
            pname = _unquote(prop[1])
            if pname == "Reference":
                prop[2] = _quote(ref)
            elif pname == "Value":
                prop[2] = _quote(val)
    for ft in _children(node, "fp_text"):
        if len(ft) >= 3:
            if ft[1] == "reference":
                ft[2] = _quote(ref)
            elif ft[1] == "value":
                ft[2] = _quote(val)

    # Update pad nets (strip stale nets first) and KiCad 11 absolute pad rotation
    for pad in _children(node, "pad"):
        pad[1:] = [c for c in pad[1:] if not (isinstance(c, list) and c and c[0] == "net")]
        pnum = _unquote(pad[1]) if len(pad) >= 2 else ""
        if pnum in pad_to_net:
            pad.append(["net", _quote(pad_to_net[pnum])])
        if rot % 360.0 != 0.0 and (at := _child(pad, "at")) and len(at) >= 3:
            old_r = float(at[3]) if len(at) >= 4 else 0.0
            new_r = (old_r + rot) % 360.0
            if len(at) >= 4:
                at[3] = f"{new_r:g}"
            else:
                at.append(f"{new_r:g}")

    return "\t" + dump_sexp(node, indent=1) + "\n"


def emit_pcb(project_dir: pathlib.Path, idx: kicad_lib.KiCadIndex | None = None) -> tuple[pathlib.Path, dict, float]:
    t0 = time.monotonic()
    idx = idx or kicad_lib.index()
    circuit, items = load_design(project_dir, idx)
    cj_sha = kicad_lib.file_sha256(project_dir / "circuit.json")
    pj_sha = kicad_lib.file_sha256(project_dir / "parts.json")
    pl_path = project_dir / "placement.json"
    overrides = json.loads(pl_path.read_text(encoding="utf-8")) if pl_path.is_file() else {}
    if overrides and (
        (overrides.get("circuit_sha256") and overrides["circuit_sha256"] != cj_sha)
        or (overrides.get("parts_sha256") and overrides["parts_sha256"] != pj_sha)
    ):
        overrides = {}
    board_cfg = {**(circuit.get("board") or {}), **((overrides.get("overrides") or {}).get("board") or {})}

    holes = str(board_cfg.get("holes") or "4xM3")
    mh_ref, mh_inset, _ = _HOLE_SPECS.get(holes, _HOLE_SPECS["4xM3"])
    mh_ast = parse_sexp(idx.fps[mh_ref].read_text(encoding="utf-8", errors="ignore")) if (holes != "none" and mh_ref in idx.fps) else None
    hole_bbox = _fp_bbox(mh_ast) if mh_ast else None

    board_meta, placed = auto_place(items, board_cfg, overrides, hole_bbox=hole_bbox)
    pl_out: dict = {
        "board": board_meta,
        "parts": placed,
        "circuit_sha256": cj_sha,
        "parts_sha256": pj_sha,
    }
    if overrides.get("overrides"):
        pruned = {k: v for k, v in overrides["overrides"].items() if k == "board" or k in placed}
        if pruned:
            pl_out["overrides"] = pruned
    pl_path.write_text(json.dumps(pl_out, indent=2) + "\n", encoding="utf-8")

    W, H = board_meta["width_mm"], board_meta["height_mm"]
    chunks = [_PCB_HEADER]
    for (x1, y1), (x2, y2) in (((0, 0), (W, 0)), ((W, 0), (W, H)), ((W, H), (0, H)), ((0, H), (0, 0))):
        chunks.append(f'\t(gr_line (start {x1:.3f} {y1:.3f}) (end {x2:.3f} {y2:.3f}) (stroke (width 0.15) (type solid)) (layer "Edge.Cuts") (uuid "{uuid.uuid4()}"))\n')
    if W >= 30.0:
        title_str = str(circuit.get("name") or kicad_lib.board_slug(project_dir))
        title = _quote(title_str)
        placed_boxes = []
        for it in items:
            p = placed[it["ref"]]
            rx0, ry0, rx1, ry1 = rot_bbox(it["bbox"], p["rot"])
            placed_boxes.append((it["ref"], p["x"] + rx0, p["y"] + ry0, p["x"] + rx1, p["y"] + ry1))
        tw = min(W - 12.0, max(10.0, len(title_str) * 0.9))
        ty = None
        for cand_y in (2.0, H - 2.0):
            tbox = (W / 2.0 - tw / 2.0, cand_y - 1.0, W / 2.0 + tw / 2.0, cand_y + 1.0)
            if not _overlaps(tbox, placed_boxes, gap=0.3):
                ty = cand_y
                break
        if ty is not None:
            chunks.append(f'\t(gr_text {title} (at {W / 2:.2f} {ty:.2f} 0) (layer "F.SilkS") (uuid "{uuid.uuid4()}") (effects (font (size 1.0 1.0) (thickness 0.15))))\n')

    if mh_ast is not None:
        for i, (hx, hy) in enumerate(((mh_inset, mh_inset), (W - mh_inset, mh_inset), (mh_inset, H - mh_inset), (W - mh_inset, H - mh_inset)), 1):
            chunks.append(_embed_fp(mh_ast, mh_ref, f"H{i}", holes.split("x")[-1], hx, hy, 0.0, {}))

    for it in items:
        p = placed[it["ref"]]
        chunks.append(_embed_fp(it["mod_ast"], it["fp_ref"], it["ref"], it["value"], p["x"], p["y"], p["rot"], it["pad_to_net"]))

    chunks.append(")\n")
    out_dir = project_dir / "board"
    out_dir.mkdir(parents=True, exist_ok=True)
    pcb_path = out_dir / f"{kicad_lib.board_slug(project_dir)}.kicad_pcb"
    pcb_path.write_text("".join(chunks), encoding="utf-8")
    return pcb_path, board_meta, round(time.monotonic() - t0, 3)


def check_and_render(pcb_path: pathlib.Path, out_dir: pathlib.Path, *, render: bool = True) -> dict:
    drc = kicad_lib.run_drc(pcb_path, out_dir / "drc.json", allow_unconnected=True)
    if render:
        renders, r_errs, dt_render = kicad_lib.render_views(pcb_path, out_dir)
    else:
        renders, r_errs, dt_render = [], [], 0.0
    errors = list(drc["errors"]) + r_errs
    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": drc["warnings"],
        "renders": renders,
        "det_drc_sec": drc["det_drc_sec"],
        "det_render_sec": dt_render,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("emit").add_argument("project", type=pathlib.Path)
    sub.add_parser("build").add_argument("project", type=pathlib.Path)
    args = ap.parse_args(argv)
    pcb_path, meta, dt_emit = emit_pcb(args.project)
    print(f"EMIT {pcb_path} ({meta['width_mm']}x{meta['height_mm']}mm) DET_EMIT={dt_emit:.3f}s")
    if args.cmd == "emit":
        return 0
    rep = check_and_render(pcb_path, args.project / "board" / "renders")
    print(f"DRC ok={rep['ok']} errors={len(rep['errors'])} warnings={rep['warnings']} renders={rep['renders']} DET_DRC={rep['det_drc_sec']:.3f}s DET_RENDER={rep['det_render_sec']:.3f}s")
    for e in rep["errors"]:
        print(f"ERR {e}", file=sys.stderr)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
