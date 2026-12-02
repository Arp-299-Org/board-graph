#!/usr/bin/env python3
"""Deterministic custom KiCad 11 .kicad_mod + ASCII ISO-10303-21 .step generator & datasheet hydrator."""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import uuid

REPO = pathlib.Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import kicad_lib
import pcb


def _safe_name(mpn: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", mpn).strip("_") or "custom_part"


def write_box_step(step_path: pathlib.Path, xmin: float, ymin: float, xmax: float, ymax: float, height_mm: float, name: str = "BODY") -> pathlib.Path:
    """Write a valid minimal ISO-10303-21 AP214 closed-shell rectangular prism in mm."""
    x0, y0, x1, y1, z0, z1 = float(xmin), float(ymin), float(xmax), float(ymax), 0.0, max(0.5, float(height_mm))
    # 8 vertices of box
    pts = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0), (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    # 12 directed edges (v_start, v_end)
    edges = [(0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6), (6, 7), (7, 4), (0, 4), (1, 5), (2, 6), (3, 7)]
    # 6 faces: (origin_pt, normal, ref_dir, [(edge_idx, same_sense), ...])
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
        f"FILE_DESCRIPTION(('Box {name}'),'2;1');",
        f"FILE_NAME('{step_path.name}','2026-01-01T00:00:00',('custom_fp'),('board-graph'),'custom_fp','custom_fp','');",
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));",
        "ENDSEC;",
        "DATA;",
        "#1=APPLICATION_CONTEXT('automotive design');",
        "#2=APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,#1);",
        "#3=PRODUCT_CONTEXT('',#1,'mechanical');",
        f"#4=PRODUCT('{name}','{name}','',(#3));",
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
        L = max(1e-6, (dx * dx + dy * dy + dz * dz) ** 0.5)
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
        f"#{eid+1}=MANIFOLD_SOLID_BREP('{name}',#{eid});",
        f"#{eid+2}=ADVANCED_BREP_SHAPE_REPRESENTATION('',(#17,#{eid+1}),#13);",
        f"#{eid+3}=SHAPE_DEFINITION_REPRESENTATION(#8,#{eid+2});",
        "ENDSEC;",
        "END-ISO-10303-21;",
    ]
    step_path.parent.mkdir(parents=True, exist_ok=True)
    step_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return step_path


def validate_pads(pads: list[dict], min_gap_mm: float = 0.22) -> list[str]:
    errs = []
    for p in pads:
        if not p.get("smd"):
            sz, dr = float(p.get("size", 2.0)), float(p.get("drill", 1.0))
            if sz < dr + 0.30:
                errs.append(f"pad {p['num']}: size {sz:.2f}mm too small for drill {dr:.2f}mm (need >= {dr + 0.30:.2f}mm)")
    for i, a in enumerate(pads):
        ax, ay = float(a["x"]), float(a["y"])
        ra = max(float(a.get("w", a.get("size", 1.8))), float(a.get("h", a.get("size", 1.8)))) / 2.0 if a.get("smd") else float(a.get("size", 2.0)) / 2.0
        for b in pads[i + 1 :]:
            bx, by = float(b["x"]), float(b["y"])
            rb = max(float(b.get("w", b.get("size", 1.8))), float(b.get("h", b.get("size", 1.8)))) / 2.0 if b.get("smd") else float(b.get("size", 2.0)) / 2.0
            d = ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5
            gap = d - (ra + rb)
            if gap < min_gap_mm:
                errs.append(f"pads {a['num']} and {b['num']} collide (center_dist={d:.2f}mm, gap={gap:.2f}mm < {min_gap_mm:.2f}mm)")
    return errs


def write_custom_footprint(project_dir: pathlib.Path, mpn: str, spec: dict) -> dict:
    body = spec["body"]
    pads = spec["pads"]
    pin_map = spec["pin_map"]
    pad_nums = {str(p["num"]) for p in pads}
    missing = [f"{k}->{v}" for k, v in pin_map.items() if str(v) not in pad_nums]
    if missing:
        raise ValueError(f"{mpn}: pin_map targets not in pads: {missing}")
    if pad_errs := validate_pads(pads):
        raise ValueError(f"{mpn}: pad geometry invalid: {'; '.join(pad_errs)}")

    safe = _safe_name(mpn)
    step_path = write_box_step(
        project_dir / "board" / "models" / f"{safe}.step",
        body["xmin"], body["ymin"], body["xmax"], body["ymax"], body.get("height_mm", 10.0), safe,
    )
    xs = [body["xmin"], body["xmax"]] + [float(p["x"]) - float(p.get("size", p.get("w", 1.8))) / 2 for p in pads] + [float(p["x"]) + float(p.get("size", p.get("w", 1.8))) / 2 for p in pads]
    ys = [body["ymin"], body["ymax"]] + [float(p["y"]) - float(p.get("size", p.get("h", 1.8))) / 2 for p in pads] + [float(p["y"]) + float(p.get("size", p.get("h", 1.8))) / 2 for p in pads]
    cx0, cy0, cx1, cy1 = min(xs) - 0.5, min(ys) - 0.5, max(xs) + 0.5, max(ys) + 0.5
    is_smd = all(p.get("smd") for p in pads)

    pad_blocks = []
    for p in pads:
        num, px, py = str(p["num"]), float(p["x"]), float(p["y"])
        if p.get("smd"):
            w, h = float(p.get("w", p.get("size", 1.2))), float(p.get("h", p.get("size", 1.2)))
            pad_blocks.append(f'\t(pad "{num}" smd roundrect (at {px:.3f} {py:.3f}) (size {w:.3f} {h:.3f}) (layers "F.Cu" "F.Mask" "F.Paste") (roundrect_rratio 0.25) (uuid "{uuid.uuid4()}"))')
        else:
            sz, dr = float(p.get("size", 2.0)), float(p.get("drill", 1.0))
            shape = "rect" if num == "1" else "circle"
            pad_blocks.append(f'\t(pad "{num}" thru_hole {shape} (at {px:.3f} {py:.3f}) (size {sz:.3f} {sz:.3f}) (drill {dr:.3f}) (layers "*.Cu" "*.Mask") (uuid "{uuid.uuid4()}"))')

    mod_lines = [
        f'(footprint "{safe}"',
        '\t(version 20260206)',
        '\t(generator "custom_fp.py")',
        '\t(layer "F.Cu")',
        f'\t(property "Reference" "REF**" (at 0 {cy0 - 1.2:.3f} 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))',
        f'\t(property "Value" "{safe}" (at 0 {cy1 + 1.2:.3f} 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))',
        f'\t(attr {"smd" if is_smd else "through_hole"})',
        f'\t(fp_rect (start {body["xmin"]:.3f} {body["ymin"]:.3f}) (end {body["xmax"]:.3f} {body["ymax"]:.3f}) (stroke (width 0.12) (type solid)) (fill none) (layer "F.SilkS"))',
        f'\t(fp_rect (start {body["xmin"]:.3f} {body["ymin"]:.3f}) (end {body["xmax"]:.3f} {body["ymax"]:.3f}) (stroke (width 0.10) (type solid)) (fill none) (layer "F.Fab"))',
        f'\t(fp_rect (start {cx0:.3f} {cy0:.3f}) (end {cx1:.3f} {cy1:.3f}) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))',
        *pad_blocks,
        f'\t(model "{str(step_path).replace(chr(92), "/")}" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))',
        ')',
    ]
    mod_path = project_dir / "board" / "local.pretty" / f"{safe}.kicad_mod"
    mod_path.parent.mkdir(parents=True, exist_ok=True)
    mod_path.write_text("\n".join(mod_lines) + "\n", encoding="utf-8")

    pj = project_dir / "parts.json"
    if pj.is_file():
        data = json.loads(pj.read_text(encoding="utf-8"))
        if mpn in (data.get("parts") or {}):
            data["parts"][mpn].update({"footprint": f"local:{safe}", "model_3d": str(step_path), "pin_map": pin_map, "hydration": "custom_ready"})
            pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"footprint": f"local:{safe}", "model_3d": str(step_path), "pin_map": pin_map}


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
        x0, y0, x1, y1 = pcb._fp_bbox(mod_path.read_text(encoding="utf-8", errors="ignore"))
        h = 2.0 if info.get("assembly") == "smt" else 10.0
        safe = _safe_name(mpn)
        sp = write_box_step(project_dir / "board" / "models" / f"{safe}.step", x0 + 0.3, y0 + 0.3, x1 - 0.3, y1 - 0.3, h, safe)
        info["model_3d"] = str(sp)
        filled += 1
    if filled:
        pj.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return filled


def hydrate_custom_parts(project_dir: pathlib.Path) -> dict:
    import pipeline

    circuit = json.loads((project_dir / "circuit.json").read_text(encoding="utf-8"))
    pj = project_dir / "parts.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    built = []
    for mpn, info in (data.get("parts") or {}).items():
        if info.get("footprint"):
            continue
        refs = info.get("refs") or []
        pins = list(((circuit.get("parts") or {}).get(refs[0], {}).get("pins") or {}).keys()) if refs else []
        ds = project_dir / "datasheets" / str(info.get("datasheet") or "")
        ds_hint = f"Read the datasheet PDF at {ds} with read_file." if ds.is_file() else f"Use the part parameters: {json.dumps(info.get('parameters') or {})}"
        sess = pipeline.AgentSession("CUSTOM_FP", project_dir, transcript=project_dir / "chat_custom_fp.txt")
        prompt = (
            f"Extract the exact PCB footprint geometry for {mpn} ({info.get('manufacturer', '')} - {info.get('description', '')}).\n"
            f"{ds_hint}\n"
            f"Circuit pins to map: {pins}\n"
            "Return ONLY a single JSON block with:\n"
            '```json\n{"body": {"xmin": -7.0, "ymin": -7.0, "xmax": 7.0, "ymax": 7.0, "height_mm": 14.0}, '
            '"pads": [{"num": "1", "x": 0.0, "y": 0.0, "drill": 1.0, "size": 1.8}], '
            '"pin_map": {"pin_name": "pad_num"}}\n```\n'
            "Use mm coordinates centered near (0,0). Ensure >= 0.25mm copper clearance between all adjacent pads and size >= drill + 0.35mm. "
            "For SMD pads set \"smd\": true, \"w\", \"h\" instead of \"drill\"."
        )
        last_err = ""
        for _attempt in range(3):
            msg = prompt if not last_err else f"Your footprint JSON failed validation:\n{last_err}\nFix the pad coordinates/sizes from the datasheet and return ONLY the corrected ```json ... ``` block."
            rc, out = sess.say(msg)
            m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", out, re.DOTALL)
            if rc != 0 or not m:
                last_err = f"no JSON block returned ({out[-150:].strip()})"
                continue
            try:
                write_custom_footprint(project_dir, mpn, json.loads(m.group(1)))
                last_err = ""
                break
            except Exception as exc:
                last_err = str(exc)
        if last_err:
            raise RuntimeError(f"failed to build valid custom footprint for {mpn}: {last_err}")
        built.append(mpn)
    filled = fill_missing_steps(project_dir)
    return {"custom_built": built, "steps_filled": filled}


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
        print(f"HYDRATE custom_built={rep['custom_built']} steps_filled={rep['steps_filled']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
