#!/usr/bin/env python3
"""Deterministic custom KiCad 11 .kicad_mod + ASCII ISO-10303-21 .step generator & datasheet hydrator."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import pathlib
import re
import sys
import time
import uuid

REPO = pathlib.Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import kicad_lib
import pcb


def write_box_step(
    step_path: pathlib.Path,
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
    height_mm: float,
    name: str = "BODY",
    flip_y: bool = True,
) -> pathlib.Path:
    """Write a valid minimal ISO-10303-21 AP214 closed-shell rectangular prism in mm.

    KiCad 2D footprints use +Y down while STEP 3D models use +Y up; flip_y=True negates Y.
    """
    x0, x1 = float(xmin), float(xmax)
    y0_in, y1_in = float(ymin), float(ymax)
    z0, z1 = 0.0, float(height_mm)
    if not all(math.isfinite(v) for v in (x0, x1, y0_in, y1_in, z1)):
        raise ValueError(f"{name}: non-finite STEP bounds")
    if x0 >= x1 or y0_in >= y1_in or z1 <= 0.0:
        raise ValueError(f"{name}: degenerate STEP bounds x=[{x0},{x1}] y=[{y0_in},{y1_in}] h={z1}")
    y0, y1 = (-y1_in, -y0_in) if flip_y else (y0_in, y1_in)
    sname = kicad_lib.safe_name(name)
    pts = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0), (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    edges = [(0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6), (6, 7), (7, 4), (0, 4), (1, 5), (2, 6), (3, 7)]
    faces = [
        (pts[0], (0, 0, -1), (1, 0, 0), [(3, False), (2, False), (1, False), (0, False)]),
        (pts[4], (0, 0, 1), (1, 0, 0), [(4, True), (5, True), (6, True), (7, True)]),
        (pts[0], (0, -1, 0), (1, 0, 0), [(0, True), (9, True), (4, False), (8, False)]),
        (pts[1], (1, 0, 0), (0, 1, 0), [(1, True), (10, True), (5, False), (9, False)]),
        (pts[2], (0, 1, 0), (-1, 0, 0), [(2, True), (11, True), (6, False), (10, False)]),
        (pts[3], (-1, 0, 0), (0, -1, 0), [(3, True), (8, True), (7, False), (11, False)]),
    ]
    lines = [
        "ISO-10303-21;",
        "HEADER;",
        f"FILE_DESCRIPTION(('Box {sname}'),'2;1');",
        f"FILE_NAME('{step_path.name}','2026-01-01T00:00:00',('custom_fp'),('board-graph'),'custom_fp','custom_fp','');",
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));",
        "ENDSEC;",
        "DATA;",
        "#1=APPLICATION_CONTEXT('automotive design');",
        "#2=APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,#1);",
        "#3=PRODUCT_CONTEXT('',#1,'mechanical');",
        f"#4=PRODUCT('{sname}','{sname}','',(#3));",
        "#5=PRODUCT_DEFINITION_FORMATION('','',#4);",
        "#6=PRODUCT_DEFINITION_CONTEXT('part definition',#1,'design');",
        "#7=PRODUCT_DEFINITION('design','',#5,#6);",
        "#8=PRODUCT_DEFINITION_SHAPE('','',#7);",
        "#9=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));",
        "#10=(NAMED_UNIT(*)PLANE_ANGLE_UNIT()SI_UNIT($,.RADIAN.));",
        "#11=(NAMED_UNIT(*)SI_UNIT($,.STERADIAN.)SOLID_ANGLE_UNIT());",
        "#12=UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-06),#9,'distance_accuracy_value','');",
        "#13=(GEOMETRIC_REPRESENTATION_CONTEXT(3)GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#12))GLOBAL_UNIT_ASSIGNED_CONTEXT((#9,#10,#11))REPRESENTATION_CONTEXT('Context3D','3D Context'));",
        "#14=CARTESIAN_POINT('',(0.,0.,0.));",
        "#15=DIRECTION('',(0.,0.,1.));",
        "#16=DIRECTION('',(1.,0.,0.));",
        "#17=AXIS2_PLACEMENT_3D('',#14,#15,#16);",
    ]
    eid = 20
    v_ids = []
    for x, y, z in pts:
        lines.append(f"#{eid}=CARTESIAN_POINT('',({x:.4f},{y:.4f},{z:.4f}));")
        lines.append(f"#{eid+1}=VERTEX_POINT('',#{eid});")
        v_ids.append(eid + 1)
        eid += 2
    ec_ids = []
    for a, b in edges:
        dx, dy, dz = pts[b][0] - pts[a][0], pts[b][1] - pts[a][1], pts[b][2] - pts[a][2]
        L = math.hypot(dx, dy, dz)
        lines.append(f"#{eid}=DIRECTION('',({dx/L:.6f},{dy/L:.6f},{dz/L:.6f}));")
        lines.append(f"#{eid+1}=VECTOR('',#{eid},1.);")
        lines.append(f"#{eid+2}=LINE('',#{v_ids[a]-1},#{eid+1});")
        lines.append(f"#{eid+3}=EDGE_CURVE('',#{v_ids[a]},#{v_ids[b]},#{eid+2},.T.);")
        ec_ids.append(eid + 3)
        eid += 4
    f_ids = []
    for orig, nrm, rdir, elist in faces:
        oe_ids = []
        for eidx, sense in elist:
            lines.append(f"#{eid}=ORIENTED_EDGE('',*,*,#{ec_ids[eidx]},{'.T.' if sense else '.F.'});")
            oe_ids.append(eid)
            eid += 1
        lines.append(f"#{eid}=EDGE_LOOP('',({','.join(f'#{i}' for i in oe_ids)}));")
        lines.append(f"#{eid+1}=FACE_OUTER_BOUND('',#{eid},.T.);")
        lines.append(f"#{eid+2}=CARTESIAN_POINT('',({orig[0]:.4f},{orig[1]:.4f},{orig[2]:.4f}));")
        lines.append(f"#{eid+3}=DIRECTION('',({nrm[0]},{nrm[1]},{nrm[2]}));")
        lines.append(f"#{eid+4}=DIRECTION('',({rdir[0]},{rdir[1]},{rdir[2]}));")
        lines.append(f"#{eid+5}=AXIS2_PLACEMENT_3D('',#{eid+2},#{eid+3},#{eid+4});")
        lines.append(f"#{eid+6}=PLANE('',#{eid+5});")
        lines.append(f"#{eid+7}=ADVANCED_FACE('',(#{eid+1}),#{eid+6},.T.);")
        f_ids.append(eid + 7)
        eid += 8
    lines += [
        f"#{eid}=CLOSED_SHELL('',({','.join(f'#{i}' for i in f_ids)}));",
        f"#{eid+1}=MANIFOLD_SOLID_BREP('{sname}',#{eid});",
        f"#{eid+2}=ADVANCED_BREP_SHAPE_REPRESENTATION('',(#17,#{eid+1}),#13);",
        f"#{eid+3}=SHAPE_DEFINITION_REPRESENTATION(#8,#{eid+2});",
        "ENDSEC;",
        "END-ISO-10303-21;",
    ]
    step_path.parent.mkdir(parents=True, exist_ok=True)
    step_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return step_path


def normalize_pads(pads: list[dict]) -> list[dict]:
    """Validate and normalize pad specs into {kind, num, x, y, w, h, drill, shape}."""
    if not isinstance(pads, list) or not pads:
        raise ValueError("pads must be a non-empty list")
    out, seen_nums = [], set()
    for i, p in enumerate(pads):
        if not isinstance(p, dict) or "x" not in p or "y" not in p:
            raise ValueError(f"pad[{i}]: missing x/y coordinates")
        x, y = float(p["x"]), float(p["y"])
        if p.get("npth") or p.get("type") == "npth":
            dr = float(p.get("drill", 0))
            if dr <= 0:
                raise ValueError(f"pad[{i}] (npth): drill must be > 0")
            out.append({"kind": "npth", "num": "", "x": x, "y": y, "w": dr, "h": dr, "drill": dr, "shape": "circle"})
            continue
        num = str(p.get("num") or "").strip()
        if not num:
            raise ValueError(f"pad[{i}]: missing pad num")
        if num in seen_nums:
            raise ValueError(f"duplicate pad num '{num}'")
        seen_nums.add(num)
        if p.get("smd"):
            w = float(p.get("w", p.get("size", 0)))
            h = float(p.get("h", p.get("size", 0)))
            if w <= 0 or h <= 0:
                raise ValueError(f"pad {num} (smd): w and h must be > 0")
            out.append({"kind": "smd", "num": num, "x": x, "y": y, "w": w, "h": h, "drill": 0.0, "shape": "rect"})
        else:
            dr = float(p.get("drill", 0))
            sz = float(p.get("size", 0))
            if dr <= 0 or sz <= 0:
                raise ValueError(f"pad {num} (thru_hole): drill and size must be > 0")
            shape = "rect" if num == "1" else "circle"
            out.append({"kind": "thru_hole", "num": num, "x": x, "y": y, "w": sz, "h": sz, "drill": dr, "shape": shape})
    return out


def _pad_gap(a: dict, b: dict) -> float:
    """Exact signed edge-to-edge distance between two normalized pads (rect or circle)."""
    if a["shape"] == "rect" and b["shape"] == "rect":
        dx = abs(a["x"] - b["x"]) - (a["w"] + b["w"]) / 2.0
        dy = abs(a["y"] - b["y"]) - (a["h"] + b["h"]) / 2.0
        return math.hypot(max(0.0, dx), max(0.0, dy)) if (dx > 0 or dy > 0) else max(dx, dy)
    if a["shape"] == "circle" and b["shape"] == "circle":
        return math.hypot(a["x"] - b["x"], a["y"] - b["y"]) - (a["w"] + b["w"]) / 2.0
    c, r = (a, b) if a["shape"] == "circle" else (b, a)
    cr, hw, hh = c["w"] / 2.0, r["w"] / 2.0, r["h"] / 2.0
    qx = max(r["x"] - hw, min(c["x"], r["x"] + hw))
    qy = max(r["y"] - hh, min(c["y"], r["y"] + hh))
    dx, dy = c["x"] - qx, c["y"] - qy
    if dx == 0.0 and dy == 0.0:
        return -cr - min(hw - abs(c["x"] - r["x"]), hh - abs(c["y"] - r["y"]))
    return math.hypot(dx, dy) - cr


MIN_PAD_GAP_MM = 0.22
MIN_NPTH_GAP_MM = 0.254
MIN_ANNULAR_MM = 0.30


def validate_pads(pads: list[dict], min_gap_mm: float = MIN_PAD_GAP_MM) -> list[str]:
    try:
        norm = normalize_pads(pads)
    except ValueError as exc:
        return [str(exc)]
    errs = []
    for p in norm:
        if p["kind"] == "thru_hole" and p["w"] < p["drill"] + MIN_ANNULAR_MM:
            errs.append(f"pad {p['num']}: size {p['w']:.2f}mm too small for drill {p['drill']:.2f}mm (need >= {p['drill'] + MIN_ANNULAR_MM:.2f}mm)")
    for i, a in enumerate(norm):
        for b in norm[i + 1 :]:
            req = MIN_NPTH_GAP_MM if (a["kind"] == "npth" or b["kind"] == "npth") else min_gap_mm
            gap = _pad_gap(a, b)
            if gap < req:
                la = a["num"] or "npth"
                lb = b["num"] or "npth"
                errs.append(f"pads {la} and {lb} collide (gap={gap:.3f}mm < {req:.3f}mm)")
    return errs


def write_custom_footprint(
    project_dir: pathlib.Path,
    mpn: str,
    spec: dict,
    expected_pins: list[str] | None = None,
    *,
    update_parts_json: bool = True,
) -> dict:
    body = spec["body"]
    xmin, ymin, xmax, ymax = float(body["xmin"]), float(body["ymin"]), float(body["xmax"]), float(body["ymax"])
    height_mm = float(body.get("height_mm", 10.0))
    if xmin >= xmax or ymin >= ymax or not (0.0 < height_mm <= 300.0) or (xmax - xmin) > 300.0 or (ymax - ymin) > 300.0:
        raise ValueError(f"{mpn}: invalid body bounds x=[{xmin},{xmax}] y=[{ymin},{ymax}] h={height_mm}")
    norm_pads = normalize_pads(spec["pads"])
    if pad_errs := validate_pads(spec["pads"]):
        raise ValueError(f"{mpn}: pad geometry invalid: {'; '.join(pad_errs)}")

    pin_map = spec.get("pin_map")
    if not isinstance(pin_map, dict) or not pin_map:
        raise ValueError(f"{mpn}: pin_map must be a non-empty dict")
    elec_nums = {p["num"] for p in norm_pads if p["kind"] != "npth"}
    missing = [f"{k}->{v}" for k, v in pin_map.items() if str(v) not in elec_nums]
    if missing:
        raise ValueError(f"{mpn}: pin_map targets not in electrical pads: {missing}")
    targets = [str(v) for v in pin_map.values()]
    if len(targets) != len(set(targets)):
        raise ValueError(f"{mpn}: pin_map maps multiple pins to the same pad: {pin_map}")
    if expected_pins:
        unmapped = [p for p in expected_pins if p not in pin_map]
        if unmapped:
            raise ValueError(f"{mpn}: pin_map missing circuit pins: {unmapped}")

    safe = kicad_lib.safe_name(mpn)
    step_rel = f"board/models/{safe}.step"
    write_box_step(project_dir / step_rel, xmin, ymin, xmax, ymax, height_mm, safe, flip_y=True)

    xs = [xmin, xmax] + [p["x"] - p["w"] / 2.0 for p in norm_pads] + [p["x"] + p["w"] / 2.0 for p in norm_pads]
    ys = [ymin, ymax] + [p["y"] - p["h"] / 2.0 for p in norm_pads] + [p["y"] + p["h"] / 2.0 for p in norm_pads]
    cx0, cy0, cx1, cy1 = min(xs) - 0.5, min(ys) - 0.5, max(xs) + 0.5, max(ys) + 0.5
    elec_pads = [p for p in norm_pads if p["kind"] != "npth"]
    is_smd = bool(elec_pads) and all(p["kind"] == "smd" for p in elec_pads)

    pad_blocks = []
    for p in norm_pads:
        px, py = p["x"], p["y"]
        if p["kind"] == "smd":
            pad_blocks.append(f'\t(pad "{p["num"]}" smd roundrect (at {px:.3f} {py:.3f}) (size {p["w"]:.3f} {p["h"]:.3f}) (layers "F.Cu" "F.Mask" "F.Paste") (roundrect_rratio 0.25) (uuid "{uuid.uuid4()}"))')
        elif p["kind"] == "npth":
            pad_blocks.append(f'\t(pad "" np_thru_hole circle (at {px:.3f} {py:.3f}) (size {p["drill"]:.3f} {p["drill"]:.3f}) (drill {p["drill"]:.3f}) (layers "*.Cu" "*.Mask") (uuid "{uuid.uuid4()}"))')
        else:
            pad_blocks.append(f'\t(pad "{p["num"]}" thru_hole {p["shape"]} (at {px:.3f} {py:.3f}) (size {p["w"]:.3f} {p["h"]:.3f}) (drill {p["drill"]:.3f}) (layers "*.Cu" "*.Mask") (uuid "{uuid.uuid4()}"))')

    p1 = next((p for p in norm_pads if p["num"] == "1"), norm_pads[0])
    dot_x, dot_y = max(cx0 + 0.25, xmin - 0.35), p1["y"]
    mod_lines = [
        f'(footprint "{safe}"',
        '\t(version 20260206)',
        '\t(generator "custom_fp.py")',
        '\t(layer "F.Cu")',
        f'\t(property "Reference" "REF**" (at 0 {cy0 - 1.2:.3f} 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))',
        f'\t(property "Value" "{safe}" (at 0 {cy1 + 1.2:.3f} 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))',
        f'\t(attr {"smd" if is_smd else "through_hole"})',
        f'\t(fp_rect (start {xmin:.3f} {ymin:.3f}) (end {xmax:.3f} {ymax:.3f}) (stroke (width 0.10) (type solid)) (fill none) (layer "F.Fab"))',
        f'\t(fp_circle (center {dot_x:.3f} {dot_y:.3f}) (end {dot_x + 0.25:.3f} {dot_y:.3f}) (stroke (width 0.15) (type solid)) (fill solid) (layer "F.SilkS"))',
        f'\t(fp_rect (start {cx0:.3f} {cy0:.3f}) (end {cx1:.3f} {cy1:.3f}) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))',
        *pad_blocks,
        f'\t(model "${{KIPRJMOD}}/models/{safe}.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))',
        ')',
    ]
    mod_path = project_dir / "board" / "local.pretty" / f"{safe}.kicad_mod"
    mod_path.parent.mkdir(parents=True, exist_ok=True)
    mod_path.write_text("\n".join(mod_lines) + "\n", encoding="utf-8")

    pj = project_dir / "parts.json"
    if update_parts_json and pj.is_file():
        data = json.loads(pj.read_text(encoding="utf-8"))
        if mpn in (data.get("parts") or {}):
            data["parts"][mpn].update({"footprint": f"local:{safe}", "model_3d": step_rel, "pin_map": pin_map, "hydration": "custom_ready"})
            pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"footprint": f"local:{safe}", "model_3d": step_rel, "pin_map": pin_map}


def fill_missing_steps(project_dir: pathlib.Path) -> int:
    pj = project_dir / "parts.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    idx = kicad_lib.index()
    filled = 0
    for mpn, info in (data.get("parts") or {}).items():
        fp_ref = info.get("footprint")
        if not fp_ref or info.get("model_3d"):
            continue
        mod_path = pcb._resolve_mod_path(project_dir, fp_ref, idx)
        if not mod_path:
            continue
        mod_text = mod_path.read_text(encoding="utf-8", errors="ignore")
        x0, y0, x1, y1 = pcb._fp_bbox(mod_text, layers=("F.Fab",)) or pcb._fp_bbox(mod_text)
        if (x1 - x0) > 1.0:
            x0, x1 = x0 + 0.3, x1 - 0.3
        if (y1 - y0) > 1.0:
            y0, y1 = y0 + 0.3, y1 - 0.3
        h = 2.0 if info.get("assembly") == "smt" else 10.0
        safe = kicad_lib.safe_name(mpn)
        step_rel = f"board/models/{safe}.step"
        write_box_step(project_dir / step_rel, x0, y0, x1, y1, h, safe, flip_y=True)
        info["model_3d"] = step_rel
        filled += 1
    if filled:
        pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return filled


def write_api500_edge_footprint(project_dir: pathlib.Path) -> pathlib.Path:
    """Deterministically generate KiCad 11 API 500-series 15-pin 0.156in (3.9624mm) card-edge gold fingers."""
    pitch = 3.9624
    pad_lines = []
    for i in range(15):
        k = str(i + 1)
        yi = (i - 7) * pitch
        pad_lines.append(f'\t(pad "{k}" connect rect (at 0.000 {yi:.3f}) (size 8.500 2.540) (layers "F.Cu" "F.Mask") (uuid "{uuid.uuid4()}"))')
        pad_lines.append(f'\t(pad "{k}" connect rect (at 0.000 {yi:.3f}) (size 8.500 2.540) (layers "B.Cu" "B.Mask") (uuid "{uuid.uuid4()}"))')
        pad_lines.append(f'\t(pad "{k}" thru_hole circle (at -3.600 {yi:.3f}) (size 0.900 0.900) (drill 0.400) (layers "*.Cu" "*.Mask") (uuid "{uuid.uuid4()}"))')
    mod_lines = [
        '(footprint "API500_Edge_15pin"',
        '\t(version 20260206)',
        '\t(generator "custom_fp.py")',
        '\t(layer "F.Cu")',
        '\t(property "Reference" "REF**" (at 0 -31.200 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))',
        '\t(property "Value" "API500_Edge_15pin" (at 0 31.200 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))',
        '\t(attr board_only exclude_from_pos_files exclude_from_bom)',
        '\t(fp_rect (start -4.400 -29.800) (end 5.800 29.800) (stroke (width 0.10) (type solid)) (fill none) (layer "F.Fab"))',
        '\t(fp_rect (start -4.800 -30.000) (end 4.800 30.000) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))',
        *pad_lines,
        ')',
    ]
    mod_path = project_dir / "board" / "local.pretty" / "API500_Edge_15pin.kicad_mod"
    mod_path.parent.mkdir(parents=True, exist_ok=True)
    mod_path.write_text("\n".join(mod_lines) + "\n", encoding="utf-8")
    return mod_path


def ensure_pcb_features(project_dir: pathlib.Path) -> int:
    pj = project_dir / "parts.json"
    if not pj.is_file():
        return 0
    data = json.loads(pj.read_text(encoding="utf-8"))
    created = 0
    for info in (data.get("parts") or {}).values():
        if info.get("footprint") == "local:API500_Edge_15pin":
            mod_path = project_dir / "board" / "local.pretty" / "API500_Edge_15pin.kicad_mod"
            if not mod_path.is_file():
                write_api500_edge_footprint(project_dir)
                created += 1
    return created


def hydrate_custom_parts(project_dir: pathlib.Path) -> dict:
    import parts
    import pipeline

    t0 = time.monotonic()
    ensure_pcb_features(project_dir)
    circuit = json.loads((project_dir / "circuit.json").read_text(encoding="utf-8"))
    pj = project_dir / "parts.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    cparts = circuit.get("parts") or {}

    log_dir = project_dir.parent if project_dir.name == "_draft" else project_dir
    todo: list[tuple[str, dict, list[str], pathlib.Path | None]] = []
    for mpn, info in (data.get("parts") or {}).items():
        if str(info.get("supplier") or "").lower() in ("module", "pcb_feature"):
            continue
        if info.get("footprint") and info.get("pin_map"):
            continue
        pins: list[str] = []
        for r in info.get("refs") or []:
            for pin in (cparts.get(r, {}).get("pins") or {}):
                if pin not in pins:
                    pins.append(pin)
        ds = kicad_lib.resolve_datasheet_path(project_dir, info.get("datasheet"))
        if not ds or not ds.is_file():
            dl = parts.try_download_pdf(str(info.get("datasheet_url") or ""), project_dir / "datasheets", mpn)
            if dl:
                info["datasheet"] = dl
                ds = project_dir / "datasheets" / dl
                pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        if (not ds or not ds.is_file()) and not info.get("manufacturer"):
            raise RuntimeError(f"{mpn}: no local datasheet PDF available (refusing to hallucinate footprint without datasheet)")
        todo.append((mpn, info, pins, ds if (ds and ds.is_file()) else None))

    def _valid_pdf(p: pathlib.Path | None) -> bool:
        if not p or not p.is_file():
            return False
        try:
            return p.read_bytes()[:5] == b"%PDF-"
        except OSError:
            return False

    def _hydrate_one(item: tuple[str, dict, list[str], pathlib.Path | None]) -> tuple[str, dict]:
        mpn, info, pins, ds = item
        sess = pipeline.AgentSession(f"CUSTOM_FP:{mpn}", project_dir, transcript=log_dir / f"chat_custom_fp_{kicad_lib.safe_name(mpn)}.txt")
        refs = info.get("refs") or []
        ctype = str((cparts.get(refs[0]) or {}).get("type") or "").lower() if refs else ""
        is_conn = bool(kicad_lib.PART_TYPES.get(ctype, {}).get("connector"))
        conn_hint = (
            "For edge connectors, orient the mating face of `body` (`F.Fab`) so it overhangs the electrical pads by > 1.0mm on the outward mating side.\n"
            if is_conn else ""
        )
        safe = kicad_lib.safe_name(mpn)
        target_pdf = project_dir / "datasheets" / f"{safe}.pdf"
        if ds is not None:
            ds_step = f"Read the datasheet PDF at {ds} with read_file.\n"
        else:
            ds_step = (
                f"1. No local datasheet PDF is downloaded yet (supplier link was unavailable/blocked). "
                f"Find and download the official manufacturer datasheet PDF for {mpn} ({info.get('manufacturer', '')}) "
                f"directly from the manufacturer's website (never bypass anti-bot walls on mouser.com), save it to `{target_pdf}`, "
                f"verify it is a real `%PDF-` file, and then read the mechanical PCB layout drawing at `{target_pdf}` with read_file.\n"
                "2. "
            )
        prompt = (
            f"Extract the exact PCB footprint geometry for {mpn} ({info.get('manufacturer', '')} - {info.get('description', '')}).\n"
            f"{ds_step}"
            f"Circuit pins to map: {pins}\n"
            "Use KiCad 2D Top View coordinates (component side looking down through PCB: +X right, +Y down) centered near (0,0). "
            "If the datasheet drawing is a Bottom View, mirror X coordinates to Top View.\n"
            f"{conn_hint}"
            "Return ONLY a single JSON block:\n"
            '```json\n{"body": {"xmin": -7.0, "ymin": -7.0, "xmax": 7.0, "ymax": 7.0, "height_mm": 14.0}, '
            '"pads": [{"num": "1", "x": 0.0, "y": 0.0, "drill": 1.0, "size": 1.8}], '
            '"pin_map": {"pin_name": "pad_num"}}\n```\n'
            f"Ensure >= {MIN_PAD_GAP_MM + 0.03:.2f}mm copper clearance between all adjacent pads (>= {MIN_NPTH_GAP_MM:.3f}mm to NPTH) and size >= drill + {MIN_ANNULAR_MM + 0.05:.2f}mm. "
            'Note: THT pad "1" is square (rect), so leave extra diagonal clearance around pad 1. '
            'For SMD pads set "smd": true, "w", "h" instead of "drill". '
            'For non-plated locating/mounting holes set "npth": true, "drill" (no "num").'
        )
        last_err = ""
        active_ds = ds
        for _attempt in range(3):
            msg = prompt if not last_err else f"Your footprint JSON failed validation:\n{last_err}\nFix the issue from the datasheet and return ONLY the corrected ```json ... ``` block."
            rc, out = sess.say(msg)
            if not _valid_pdf(active_ds):
                if _valid_pdf(target_pdf):
                    active_ds = target_pdf
                elif (project_dir / "datasheets").is_dir():
                    for cand in sorted((project_dir / "datasheets").glob("*.pdf")):
                        if safe.lower() in cand.stem.lower() and _valid_pdf(cand):
                            active_ds = cand
                            break
            if not _valid_pdf(active_ds):
                last_err = f"no valid local %PDF- saved at {target_pdf} (refusing to hallucinate footprint without a verified datasheet PDF)"
                continue
            spec = kicad_lib.extract_json_block(out) if rc == 0 else None
            if not spec:
                last_err = f"no JSON block returned ({out[-150:].strip()})"
                continue
            try:
                res = write_custom_footprint(project_dir, mpn, spec, expected_pins=pins, update_parts_json=False)
                if ds is None and active_ds is not None:
                    res["datasheet"] = active_ds.name
                    if os.environ.get("PARTS_NO_CACHE") != "1":
                        try:
                            parts._PDF_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                            (parts._PDF_CACHE_DIR / f"{safe}.pdf").write_bytes(active_ds.read_bytes())
                        except OSError:
                            pass
                return mpn, res
            except Exception as exc:
                last_err = str(exc)
        if not _valid_pdf(active_ds):
            raise RuntimeError(f"{mpn}: no local datasheet PDF available (refusing to hallucinate footprint without datasheet): {last_err}")
        raise RuntimeError(f"failed to build valid custom footprint for {mpn}: {last_err}")

    built = []
    llm_wall = 0.0
    if todo:
        t_pool0 = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
            results = list(pool.map(_hydrate_one, todo))
        llm_wall = time.monotonic() - t_pool0
        data = json.loads(pj.read_text(encoding="utf-8"))
        for mpn, res in results:
            built.append(mpn)
            if mpn in (data.get("parts") or {}):
                data["parts"][mpn].update({**res, "hydration": "custom_ready"})
                data["parts"][mpn].pop("hydration_error", None)
        pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    filled = fill_missing_steps(project_dir)
    det_s = max(0.0, (time.monotonic() - t0) - llm_wall)
    return {"custom_built": built, "steps_filled": filled, "llm_s": round(llm_wall, 2), "det_s": round(det_s, 2)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply"); a.add_argument("project", type=pathlib.Path); a.add_argument("mpn"); a.add_argument("--spec", type=pathlib.Path, required=True)
    sub.add_parser("fill-steps").add_argument("project", type=pathlib.Path)
    sub.add_parser("hydrate").add_argument("project", type=pathlib.Path)
    args = ap.parse_args(argv)
    if args.cmd == "apply":
        res = write_custom_footprint(args.project, args.mpn, json.loads(args.spec.read_text(encoding="utf-8")))
        print(f"CUSTOM_FP {args.mpn} -> {res['footprint']} step={res['model_3d']}")
    elif args.cmd == "fill-steps":
        print(f"FILLED_STEPS={fill_missing_steps(args.project)}")
    else:
        rep = hydrate_custom_parts(args.project)
        print(f"HYDRATE custom_built={rep['custom_built']} steps_filled={rep['steps_filled']} llm={rep['llm_s']}s det={rep['det_s']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
