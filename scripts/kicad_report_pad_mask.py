"""Report pads whose copper is not exposed through the solder mask.

The fabricated V2 carrier shipped with hand-soldered through-hole lands under
solder mask.  This offline
report lists every pad that has copper on a layer without a matching mask
aperture, plus the board-level mask expansion, so that a board's package can be
checked against the same failure before any order.

Usage (offline, read-only):
  python3 scripts/kicad_report_pad_mask.py --board <path>.kicad_pcb
"""

from __future__ import annotations

import argparse
import json
import pathlib

import kicad_sexp as sexp

_PAD_KIND = {
    "thru_hole": "PTH",
    "smd": "SMD",
    "np_thru_hole": "NPTH",
    "connect": "CONN",
}


def _float_child(node, tag: str) -> float | None:
    found = sexp.child(node, tag)
    if found and len(found) >= 2:
        try:
            return float(found[1])
        except ValueError:
            return None
    return None


def _fp_ref(fp) -> str:
    ref = sexp.prop(fp, "Reference")
    if ref is not None:
        return str(ref)
    for item in sexp.children(fp, "fp_text"):
        if len(item) >= 3 and item[1] == "reference":
            return str(item[2])
    return ""


def _pad_layers(pad) -> set[str]:
    found = sexp.child(pad, "layers")
    if not found:
        return set()
    out: set[str] = set()
    for raw in found[1:]:
        name = str(raw)
        if name in ("*.Cu", "F&B.Cu"):
            out.update(("F.Cu", "B.Cu"))
        elif name == "*.Mask":
            out.update(("F.Mask", "B.Mask"))
        else:
            out.add(name)
    return out


def pad_report(board_path: str | pathlib.Path) -> dict:
    path = pathlib.Path(board_path)
    root = sexp.parse(path.read_text(encoding="utf-8"))
    setup = sexp.child(root, "setup") or []
    board_mask_exp = _float_child(setup, "pad_to_mask_clearance")
    if board_mask_exp is None:
        board_mask_exp = 0.0
    board_mask_min_web = _float_child(setup, "solder_mask_min_width")
    if board_mask_min_web is None:
        board_mask_min_web = 0.0
    tent_f = True
    tent_b = True
    tent_node = sexp.child(setup, "tent_vias_front")
    if tent_node and len(tent_node) >= 2:
        tent_f = str(tent_node[1]).lower() not in ("no", "false", "0")
    tent_node_b = sexp.child(setup, "tent_vias_back")
    if tent_node_b and len(tent_node_b) >= 2:
        tent_b = str(tent_node_b[1]).lower() not in ("no", "false", "0")

    findings, counted, net_tie_pads = [], 0, 0
    for fp in sexp.children(root, "footprint"):
        pads = sexp.children(fp, "pad")
        if sexp.child(fp, "net_tie_pad_groups") is not None:
            net_tie_pads += len(pads)  # a net tie (NT1) is copper joining two nets under mask by design, not a hand-solder land
            continue
        fp_local = _float_child(fp, "solder_mask_margin")
        ref = _fp_ref(fp)
        for pad in pads:
            counted += 1
            pad_num = str(pad[1]) if len(pad) >= 2 else ""
            raw_type = str(pad[2]) if len(pad) >= 3 else ""
            kind = _PAD_KIND.get(raw_type, raw_type)
            if kind == "NPTH":
                continue
            layers = _pad_layers(pad)
            has_cu_f, has_cu_b = "F.Cu" in layers, "B.Cu" in layers
            has_mask_f, has_mask_b = "F.Mask" in layers, "B.Mask" in layers
            missing = []
            if has_cu_f and not has_mask_f:
                missing.append("F.Mask")
            if has_cu_b and not has_mask_b:
                missing.append("B.Mask")
            local = _float_child(pad, "solder_mask_margin")
            eff = local if local is not None else (fp_local if fp_local is not None else board_mask_exp)
            size_node = sexp.child(pad, "size")
            sx = float(size_node[1]) if size_node and len(size_node) >= 3 else 0.0
            sy = float(size_node[2]) if size_node and len(size_node) >= 3 else 0.0
            closed = eff < 0 and (2 * -eff >= min(sx, sy))
            net_node = sexp.child(pad, "net")
            net_name = str(net_node[2]) if net_node and len(net_node) >= 3 else ""
            if missing or closed:
                findings.append({
                    "ref": ref, "pad": pad_num, "kind": kind,
                    "net": net_name, "missing_mask_layers": missing,
                    "effective_mask_expansion_mm": round(eff, 3), "aperture_closed": closed,
                })
    return {
        "board": str(path),
        "pads_checked": counted,
        "pads_skipped": {"net_tie": net_tie_pads},  # with pads_checked, every pad the board has
        "board_mask_expansion_mm": round(board_mask_exp, 3),
        "board_mask_min_web_mm": round(board_mask_min_web, 3),
        "tent_vias_front": tent_f,
        "tent_vias_back": tent_b,
        "findings": findings,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", required=True)
    ap.add_argument("--json")
    a = ap.parse_args()
    rep = pad_report(a.board)
    print(f"board: {rep['board']}")
    print(f"pads checked: {rep['pads_checked']}  mask expansion: {rep['board_mask_expansion_mm']} mm  "
          f"min web: {rep['board_mask_min_web_mm']} mm  tent vias F/B: {rep['tent_vias_front']}/{rep['tent_vias_back']}")
    print(f"pads without a mask aperture over their copper: {len(rep['findings'])}")
    for f in rep["findings"]:
        print(f"  {f['ref']}.{f['pad']} {f['kind']} {f['net']} missing={f['missing_mask_layers']} "
              f"exp={f['effective_mask_expansion_mm']} closed={f['aperture_closed']}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(rep, fh, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
