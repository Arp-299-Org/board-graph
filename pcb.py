#!/usr/bin/env python3
"""Deterministic KiCad 11 .kicad_pcb emitter, courtyard-aware auto-placer, DRC, and 3D/2D renderer."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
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
_EDGE_TYPES = {"dc_jack": "top", "jack_1_4": "left", "jack_3_5": "right", "xlr": "top", "midi_din": "top", "pot": "bottom", "encoder": "bottom", "toggle": "bottom", "led": "bottom"}
_HARD_DRC = {"courtyard_overlap", "clearance", "copper_edge_clearance", "hole_clearance", "shorting_items"}


def _find_block(text: str, start: int) -> int:
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
    raise ValueError("unbalanced S-expression")


def _strip_top_tokens(mod_text: str, names: tuple[str, ...]) -> str:
    for name in names:
        while True:
            m = re.search(rf"\n?\s*\({re.escape(name)}\b", mod_text)
            if not m:
                break
            end = _find_block(mod_text, mod_text.index("(", m.start()))
            mod_text = mod_text[: m.start()] + mod_text[end:]
    return mod_text


def _replace_property(mod_text: str, prop: str, val: str) -> str:
    safe = val.replace('"', "")
    return re.sub(rf'(\(property\s+"{re.escape(prop)}"\s+)"[^"]*"', rf'\1"{safe}"', mod_text, count=1)


def _inject_pad_nets(mod_text: str, pad_to_net: dict[str, str]) -> str:
    if not pad_to_net:
        return mod_text
    out, pos = [], 0
    for m in re.finditer(r'\(pad\s+"([^"]+)"', mod_text):
        pnum = m.group(1)
        if pnum not in pad_to_net:
            continue
        end = _find_block(mod_text, m.start())
        block = mod_text[m.start() : end]
        if "(net " not in block:
            block = block[:-1] + f'\n\t\t(net "{pad_to_net[pnum]}")\n\t)'
        out.append(mod_text[pos : m.start()])
        out.append(block)
        pos = end
    out.append(mod_text[pos:])
    return "".join(out)


def _set_model_path(mod_text: str, abs_step: str | None) -> str:
    if not abs_step:
        return mod_text
    safe = abs_step.replace("\\", "/")
    mod_text = _strip_top_tokens(mod_text, ("model",))
    return mod_text[:-1] + f'\n\t(model "{safe}"\n\t\t(offset (xyz 0 0 0))\n\t\t(scale (xyz 1 1 1))\n\t\t(rotate (xyz 0 0 0))\n\t)\n)'


def _fp_bbox(mod_text: str) -> tuple[float, float, float, float]:
    xs, ys = [], []
    for m in re.finditer(r"\((?:fp_rect|fp_line|fp_poly|fp_circle)\b", mod_text):
        blk = mod_text[m.start() : _find_block(mod_text, m.start())]
        if '"F.CrtYd"' not in blk:
            continue
        if blk.startswith("(fp_circle"):
            cm = re.search(r"\(center\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)\)", blk)
            em = re.search(r"\(end\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)\)", blk)
            if cm and em:
                cx, cy = float(cm.group(1)), float(cm.group(2))
                r = math.hypot(float(em.group(1)) - cx, float(em.group(2)) - cy)
                xs += [cx - r, cx + r]
                ys += [cy - r, cy + r]
        else:
            for xm in re.finditer(r"\((?:start|end|xy)\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)\)", blk):
                xs.append(float(xm.group(1)))
                ys.append(float(xm.group(2)))
    if not xs:
        for m in re.finditer(r'\(pad\s+"[^"]*"', mod_text):
            blk = mod_text[m.start() : _find_block(mod_text, m.start())]
            am = re.search(r"\(at\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)", blk)
            sm = re.search(r"\(size\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)", blk)
            if am:
                cx, cy = float(am.group(1)), float(am.group(2))
                hw = float(sm.group(1)) / 2 if sm else 0.8
                hh = float(sm.group(2)) / 2 if sm else 0.8
                xs += [cx - hw, cx + hw]
                ys += [cy - hh, cy + hh]
    if not xs:
        return (-1.5, -1.5, 1.5, 1.5)
    return (min(xs), min(ys), max(xs), max(ys))


def _resolve_mod_path(project_dir: pathlib.Path, fp_ref: str, idx: kicad_lib.KiCadIndex) -> pathlib.Path | None:
    if fp_ref in idx.fps:
        return idx.fps[fp_ref]
    name = fp_ref.split(":", 1)[-1]
    local = project_dir / "board" / "local.pretty" / f"{name}.kicad_mod"
    return local if local.is_file() else None


def load_design(project_dir: pathlib.Path, idx: kicad_lib.KiCadIndex | None = None) -> tuple[dict, list[dict]]:
    idx = idx or kicad_lib.index()
    circuit = json.loads((project_dir / "circuit.json").read_text(encoding="utf-8"))
    parts_data = json.loads((project_dir / "parts.json").read_text(encoding="utf-8"))
    ref_to_part: dict[str, dict] = {}
    for mpn, info in (parts_data.get("parts") or {}).items():
        for ref in info.get("refs") or []:
            ref_to_part[ref] = info
    items, errs = [], []
    for ref, cspec in (circuit.get("parts") or {}).items():
        pinfo = ref_to_part.get(ref)
        if not pinfo:
            errs.append(f"{ref}: missing from parts.json")
            continue
        fp_ref, pmap = pinfo.get("footprint"), pinfo.get("pin_map")
        if not fp_ref:
            errs.append(f"{ref} ({pinfo.get('mpn', '?')}): missing footprint")
            continue
        if not pmap:
            errs.append(f"{ref} ({pinfo.get('mpn', '?')}): missing pin_map")
            continue
        mod_path = _resolve_mod_path(project_dir, fp_ref, idx)
        if not mod_path:
            errs.append(f"{ref}: footprint file not found for {fp_ref}")
            continue
        mod_text = mod_path.read_text(encoding="utf-8", errors="ignore")
        bbox = _fp_bbox(mod_text)
        pad_to_net = {str(pmap[pin]): str(net) for pin, net in (cspec.get("pins") or {}).items() if pin in pmap}
        val = str(cspec.get("value") or cspec.get("part") or pinfo.get("mpn") or ref)
        m3d = pinfo.get("model_3d")
        if m3d and not pathlib.Path(m3d).is_absolute():
            m3d = str((project_dir / m3d).resolve())
        items.append({
            "ref": ref, "type": str(cspec.get("type") or ""), "value": val,
            "fp_ref": fp_ref, "model_3d": m3d, "mod_text": mod_text,
            "bbox": bbox, "w": round(bbox[2] - bbox[0], 2), "h": round(bbox[3] - bbox[1], 2),
            "pad_to_net": pad_to_net, "nets": set(pad_to_net.values()) - {"GND", "AGND"},
        })
    if errs:
        raise ValueError("Cannot emit PCB; unhydrated parts:\n  - " + "\n  - ".join(errs))
    return circuit, items


def auto_place(items: list[dict], board_cfg: dict, overrides: dict | None = None) -> tuple[dict, dict[str, dict]]:
    total_area = sum(max(4.0, it["w"] + 2.5) * max(4.0, it["h"] + 2.5) for it in items)
    auto_w = max(60.0, math.ceil(math.sqrt(total_area * 3.0) / 5.0) * 5.0)
    auto_h = max(45.0, math.ceil((total_area * 3.0 / auto_w) / 5.0) * 5.0)
    W = float(board_cfg.get("width_mm") or auto_w)
    H = float(board_cfg.get("height_mm") or auto_h)
    fixed_h = "height_mm" in board_cfg
    holes = str(board_cfg.get("holes") or "4xM3")

    explicit_edges: dict[str, str] = {}
    for side, refs in (board_cfg.get("edges") or {}).items():
        for r in refs:
            explicit_edges[r] = side
    edge_groups: dict[str, list[dict]] = {"top": [], "bottom": [], "left": [], "right": []}
    interior: list[dict] = []
    lr_toggle = 0
    for it in items:
        side = explicit_edges.get(it["ref"]) or _EDGE_TYPES.get(it["type"])
        if side == "left" and it["ref"] not in explicit_edges:
            side = "left" if lr_toggle % 2 == 0 else "right"
            lr_toggle += 1
        if side in edge_groups:
            edge_groups[side].append(it)
        else:
            interior.append(it)

    placed: dict[str, dict] = {}
    # Reserve non-overlapping bands for top/bottom/left/right edges
    top_h = max((it["h"] for it in edge_groups["top"]), default=0.0)
    bot_h = max((it["h"] for it in edge_groups["bottom"]), default=0.0)
    left_w = max((it["w"] for it in edge_groups["left"]), default=0.0)
    right_w = max((it["w"] for it in edge_groups["right"]), default=0.0)
    top_pad = 9.0 + (top_h + 3.0 if edge_groups["top"] else 0.0)
    bot_pad = 9.0 + (bot_h + 3.0 if edge_groups["bottom"] else 0.0)
    left_pad = 9.0 + (left_w + 3.0 if edge_groups["left"] else 0.0)
    right_pad = 9.0 + (right_w + 3.0 if edge_groups["right"] else 0.0)

    if "width_mm" not in board_cfg:
        top_w = sum(it["w"] + 3.0 for it in edge_groups["top"]) + 24.0
        bot_w = sum(it["w"] + 3.0 for it in edge_groups["bottom"]) + 24.0
        W = max(W, math.ceil(max(left_pad + right_pad + 30.0, top_w, bot_w) / 5.0) * 5.0)

    # Place top, left, right, and interior parts FIRST so final H is known before placing bottom edge!
    cur_x = 12.0
    for it in edge_groups["top"]:
        xmin, ymin, xmax, ymax = it["bbox"]
        placed[it["ref"]] = {"x": round(cur_x - xmin, 2), "y": round(5.0 - ymin, 2), "rot": 0.0, "w": it["w"], "h": it["h"], "fp": it["fp_ref"]}
        cur_x += it["w"] + 3.0

    max_content_y = top_pad
    for side in ("left", "right"):
        cur_y = top_pad
        for it in edge_groups[side]:
            xmin, ymin, xmax, ymax = it["bbox"]
            cx = (5.0 - xmin) if side == "left" else (W - 5.0 - xmax)
            placed[it["ref"]] = {"x": round(cx, 2), "y": round(cur_y - ymin, 2), "rot": 0.0, "w": it["w"], "h": it["h"], "fp": it["fp_ref"]}
            cur_y += it["h"] + 3.0
        max_content_y = max(max_content_y, cur_y)

    # Pack interior parts in clean non-overlapping rows (ICs/headers first, then passives)
    interior.sort(key=lambda it: (0 if it["type"] in ("opamp", "dac", "opto", "ldo", "header") else 1, -it["w"] * it["h"], it["ref"]))

    cur_x, cur_y, row_h = left_pad, top_pad, 0.0
    max_x = W - right_pad
    for it in interior:
        xmin, ymin, xmax, ymax = it["bbox"]
        if cur_x + it["w"] > max_x and cur_x > left_pad:
            cur_x = left_pad
            cur_y += row_h + 2.5
            row_h = 0.0
        placed[it["ref"]] = {"x": round(cur_x - xmin, 2), "y": round(cur_y - ymin, 2), "rot": 0.0, "w": it["w"], "h": it["h"], "fp": it["fp_ref"]}
        cur_x += it["w"] + 2.5
        row_h = max(row_h, it["h"])
    max_content_y = max(max_content_y, cur_y + row_h + 2.5)
    H = max(H, math.ceil((max_content_y + bot_pad) / 5.0) * 5.0)

    # Place bottom edge parts LAST using final H
    cur_x = 12.0
    for it in edge_groups["bottom"]:
        xmin, ymin, xmax, ymax = it["bbox"]
        placed[it["ref"]] = {"x": round(cur_x - xmin, 2), "y": round(H - 5.0 - ymax, 2), "rot": 0.0, "w": it["w"], "h": it["h"], "fp": it["fp_ref"]}
        cur_x += it["w"] + 3.0

    # Apply explicit overrides from placement.json
    has_ov = bool((overrides or {}).get("parts"))
    for ref, ov in ((overrides or {}).get("parts") or {}).items():
        if ref in placed and isinstance(ov, dict):
            for k in ("x", "y", "rot"):
                if k in ov:
                    placed[ref][k] = float(ov[k])

    # Mathematical courtyard overlap invariant for auto-placement
    if not has_ov:
        boxes = []
        for it in items:
            p = placed[it["ref"]]
            x0, y0, x1, y1 = it["bbox"]
            boxes.append((it["ref"], p["x"] + x0, p["y"] + y0, p["x"] + x1, p["y"] + y1))
        for i, (r1, ax0, ay0, ax1, ay1) in enumerate(boxes):
            for r2, bx0, by0, bx1, by1 in boxes[i + 1 :]:
                if ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0:
                    raise ValueError(f"auto_place courtyard overlap between {r1} and {r2}")
    return {"width_mm": W, "height_mm": H, "holes": holes}, placed


def _embed_fp(mod_text: str, fp_ref: str, ref: str, val: str, x: float, y: float, rot: float, pad_to_net: dict[str, str], abs_step: str | None) -> str:
    txt = mod_text.strip()
    txt = re.sub(r'^\(footprint\s+"[^"]*"', f'(footprint "{fp_ref}"', txt, count=1)
    txt = _strip_top_tokens(txt, ("version", "generator", "generator_version"))
    txt = re.sub(r'\(uuid\s+"[^"]*"\)', lambda _: f'(uuid "{uuid.uuid4()}")', txt)
    ins = f'\n\t(uuid "{uuid.uuid4()}")\n\t(transform\n\t\t(translate {x:.3f} {y:.3f})\n\t\t(rotate {rot:.1f})\n\t\t(scale 1 1)\n\t)'
    txt = re.sub(r'(\(layer\s+"[^"]+"\))', r"\1" + ins, txt, count=1)
    txt = _replace_property(txt, "Reference", ref)
    txt = _replace_property(txt, "Value", val)
    txt = _inject_pad_nets(txt, pad_to_net)
    txt = _set_model_path(txt, abs_step)
    return "\t" + txt.replace("\n", "\n\t") + "\n"


def emit_pcb(project_dir: pathlib.Path, idx: kicad_lib.KiCadIndex | None = None) -> tuple[pathlib.Path, dict, float]:
    t0 = time.monotonic()
    idx = idx or kicad_lib.index()
    circuit, items = load_design(project_dir, idx)
    pl_path = project_dir / "placement.json"
    overrides = json.loads(pl_path.read_text(encoding="utf-8")) if pl_path.is_file() else {}
    board_cfg = {**(circuit.get("board") or {}), **(overrides.get("board") or {})}
    board_meta, placed = auto_place(items, board_cfg, overrides)
    pl_path.write_text(json.dumps({"board": board_meta, "parts": placed}, indent=2) + "\n", encoding="utf-8")

    W, H = board_meta["width_mm"], board_meta["height_mm"]
    chunks = [_PCB_HEADER]
    # Edge.Cuts rectangle
    for (x1, y1), (x2, y2) in (((0, 0), (W, 0)), ((W, 0), (W, H)), ((W, H), (0, H)), ((0, H), (0, 0))):
        chunks.append(f'\t(gr_line (start {x1:.3f} {y1:.3f}) (end {x2:.3f} {y2:.3f}) (stroke (width 0.15) (type solid)) (layer "Edge.Cuts") (uuid "{uuid.uuid4()}"))\n')
    title = str(circuit.get("name") or project_dir.name).replace('"', "")
    chunks.append(f'\t(gr_text "{title}" (at {W / 2:.2f} 2.0 0) (layer "F.SilkS") (uuid "{uuid.uuid4()}") (effects (font (size 1.2 1.2) (thickness 0.18))))\n')

    # Mounting holes
    mh_ref = "MountingHole:MountingHole_3.2mm_M3"
    if board_meta.get("holes") != "none" and mh_ref in idx.fps:
        mh_txt = idx.fps[mh_ref].read_text(encoding="utf-8", errors="ignore")
        for i, (hx, hy) in enumerate(((4.0, 4.0), (W - 4.0, 4.0), (4.0, H - 4.0), (W - 4.0, H - 4.0)), 1):
            chunks.append(_embed_fp(mh_txt, mh_ref, f"H{i}", "M3", hx, hy, 0.0, {}, None))

    # Circuit footprints
    for it in items:
        p = placed[it["ref"]]
        chunks.append(_embed_fp(it["mod_text"], it["fp_ref"], it["ref"], it["value"], p["x"], p["y"], p["rot"], it["pad_to_net"], it["model_3d"]))

    chunks.append(")\n")
    out_dir = project_dir / "board"
    out_dir.mkdir(parents=True, exist_ok=True)
    pcb_path = out_dir / f"{project_dir.name}.kicad_pcb"
    pcb_path.write_text("".join(chunks), encoding="utf-8")
    return pcb_path, board_meta, round(time.monotonic() - t0, 3)


def check_and_render(pcb_path: pathlib.Path, out_dir: pathlib.Path) -> dict:
    cli = os.environ.get("KICAD_CLI") or shutil.which("kicad-cli-nightly") or shutil.which("kicad-cli") or "kicad-cli-nightly"
    out_dir.mkdir(parents=True, exist_ok=True)
    drc_path = out_dir / "drc.json"
    t0 = time.monotonic()
    drc_run = subprocess.run([cli, "pcb", "drc", "--format", "json", "--severity-all", "--output", str(drc_path), str(pcb_path)], capture_output=True, text=True, timeout=60)
    det_drc = round(time.monotonic() - t0, 3)
    if drc_run.returncode != 0 or not drc_path.is_file():
        return {"ok": False, "errors": [f"kicad-cli drc failed: {drc_run.stderr[-250:].strip()}"], "warnings": 0, "renders": [], "det_drc_sec": det_drc, "det_render_sec": 0.0}

    drc = json.loads(drc_path.read_text(encoding="utf-8"))
    errors, warns = [], 0
    for v in drc.get("violations") or []:
        vtype, sev = str(v.get("type") or ""), str(v.get("severity") or "")
        if vtype in ("unconnected_items", "unconnected"):
            continue
        if sev == "error" or vtype in _HARD_DRC:
            errors.append(f"{vtype}: {v.get('description', '')}")
        else:
            warns += 1

    m_dir = kicad_lib.index().model_dir
    dvar = ["-D", f"KICAD10_3DMODEL_DIR={m_dir}"] if m_dir else []
    jobs = [
        ("3d_top.png", [cli, "pcb", "render", "--side", "top", "--quality", "basic", "--background", "opaque", *dvar, "-o", str(out_dir / "3d_top.png"), str(pcb_path)]),
        ("3d_bottom.png", [cli, "pcb", "render", "--side", "bottom", "--quality", "basic", "--background", "opaque", *dvar, "-o", str(out_dir / "3d_bottom.png"), str(pcb_path)]),
        ("3d_iso.png", [cli, "pcb", "render", "--side", "top", "--rotate", "-45,0,30", "--perspective", "--quality", "basic", "--background", "opaque", *dvar, "-o", str(out_dir / "3d_iso.png"), str(pcb_path)]),
        ("2d_top.svg", [cli, "pcb", "export", "svg", "--layers", "F.Cu,F.SilkS,F.CrtYd,Edge.Cuts", "-o", str(out_dir / "2d_top.svg"), str(pcb_path)]),
    ]
    t1 = time.monotonic()
    renders = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [(name, pool.submit(subprocess.run, cmd, capture_output=True, text=True, timeout=60)) for name, cmd in jobs]
        for name, fut in futs:
            r = fut.result()
            p = out_dir / name
            if r.returncode == 0 and p.is_file() and p.stat().st_size > 0:
                renders.append(name)
            else:
                errors.append(f"render {name} failed: {(r.stderr or r.stdout)[-180:].strip()}")
    return {"ok": len(errors) == 0, "errors": errors, "warnings": warns, "renders": renders, "det_drc_sec": det_drc, "det_render_sec": round(time.monotonic() - t1, 3)}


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
