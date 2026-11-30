#!/usr/bin/env python3
"""Generate JLC-compatible full BOM/CPL source files from the repaired PCB.

These name every fitted part, the hand-soldered ones too, and are never uploaded as they are:
kicad_finalize_jlc_outputs.py writes the factory's SMT-only files from them. Nothing is written while a
part's LCSC Part # and Supplier Part disagree (board_graph_actions.lcsc_field_findings).

Placement coordinates intentionally use the board's absolute coordinate system.
The production Gerbers and Excellon files are exported with an absolute origin,
so using KiCad's auxiliary origin here would offset every assembly placement.

Rotation: front-side parts carry KiCad's angle. Back-side parts carry the angle
mirrored, (180 - KiCad angle), because that is how JLCPCB's placement viewer
reads the back side (preserving 90 and -90 while flipping 0 and 180 by half a turn).
"""

from __future__ import annotations

import argparse
import csv
import math
import pathlib

import kicad_sexp as sexp
from board_graph_actions import lcsc_field_findings


def _fp_fields(fp) -> dict[str, str]:
    return {
        str(c[1]): str(c[2])
        for c in sexp.children(fp, "property")
        if len(c) >= 3
    }


def _fp_ref(fp, fields: dict[str, str]) -> str:
    if "Reference" in fields:
        return fields["Reference"]
    for item in sexp.children(fp, "fp_text"):
        if len(item) >= 3 and item[1] == "reference":
            return str(item[2])
    return ""


def _fp_val(fp, fields: dict[str, str]) -> str:
    if "Value" in fields:
        return fields["Value"]
    for item in sexp.children(fp, "fp_text"):
        if len(item) >= 3 and item[1] == "value":
            return str(item[2])
    return ""


def _fp_attrs(fp) -> set[str]:
    node = sexp.child(fp, "attr")
    return {str(tok) for tok in node[1:]} if node else set()


def _fp_at(fp) -> tuple[float, float, float]:
    node = sexp.child(fp, "at")
    if not node or len(node) < 3:
        return 0.0, 0.0, 0.0
    x = float(node[1])
    y = float(node[2])
    angle = float(node[3]) if len(node) >= 4 else 0.0
    return x, y, angle


def jlc_rotation(kicad_angle: float, top: bool) -> float:
    """CPL angle JLCPCB needs: KiCad's on the front, mirrored (180 - a) on the back.

    Normalised to (-180, 180]. Kept identical to the copy in
    kicad_finalize_jlc_outputs.py, which validates against it.
    """
    angle = kicad_angle if top else 180.0 - kicad_angle
    angle = (angle + 180.0) % 360.0 - 180.0
    if math.isclose(angle, -180.0, abs_tol=1e-9):
        angle = 180.0
    return round(angle, 4) + 0.0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--board", type=pathlib.Path, required=True)
    parser.add_argument("--production", type=pathlib.Path, required=True)
    parser.add_argument("--base-name", required=True)
    args = parser.parse_args()

    root = sexp.parse(args.board.resolve().read_text(encoding="utf-8"))
    production = args.production.resolve()
    footprints = []
    for fp in sexp.children(root, "footprint"):
        attrs = _fp_attrs(fp)
        if "exclude_from_bom" in attrs or "dnp" in attrs:
            continue
        fields = _fp_fields(fp)
        ref = _fp_ref(fp, fields)
        val = _fp_val(fp, fields)
        fpid = str(fp[1]) if len(fp) >= 2 else ""
        lib_item = fpid.split(":", 1)[-1]
        layer_node = sexp.child(fp, "layer")
        layer = str(layer_node[1]) if layer_node and len(layer_node) >= 2 else "F.Cu"
        x, y, angle = _fp_at(fp)
        footprints.append({
            "ref": ref,
            "val": val,
            "lib_item": lib_item,
            "smd": "smd" in attrs,
            "fields": fields,
            "top": layer == "F.Cu",
            "x": x,
            "y": y,
            "angle": angle,
        })
    footprints.sort(key=lambda item: item["ref"])

    # The BOM below takes LCSC Part # first, so it must name the part Supplier Part (the schematic's) names.
    disagreements = lcsc_field_findings(
        (item["ref"], item["smd"], item["fields"].get("LCSC Part #"), item["fields"].get("Supplier Part"))
        for item in footprints)
    if disagreements:
        names = ", ".join(sorted({line.split(":", 1)[0] for line in disagreements}))
        raise SystemExit(f"Refusing to write the order files: LCSC Part # and Supplier Part disagree on {names}.\n"
                         + "\n".join(disagreements))
    production.mkdir(parents=True, exist_ok=True)

    bom_path = production / f"{args.base_name}_bom.csv"
    with bom_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["Designator", "Footprint", "Quantity", "Value", "LCSC Part #"],
        )
        writer.writeheader()
        for item in footprints:
            writer.writerow(
                {
                    "Designator": item["ref"],
                    "Footprint": item["lib_item"],
                    "Quantity": "1",
                    "Value": item["val"],
                    "LCSC Part #": item["fields"].get("LCSC Part #", item["fields"].get("Supplier Part", "")),
                }
            )

    positions_path = production / f"{args.base_name}_positions.csv"
    with positions_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["Designator", "Mid X", "Mid Y", "Rotation", "Layer"],
        )
        writer.writeheader()
        for item in footprints:
            writer.writerow(
                {
                    "Designator": item["ref"],
                    "Mid X": round(item["x"], 6),
                    "Mid Y": round(-item["y"], 6),
                    "Rotation": jlc_rotation(item["angle"], item["top"]),
                    "Layer": "top" if item["top"] else "bottom",
                }
            )

    designators = production / f"{args.base_name}_designators.csv"
    designators.write_text(
        "".join(f"{item['ref']}:1\n" for item in footprints),
        encoding="utf-8",
    )
    print(
        f"components={len(footprints)} bom={bom_path.name} "
        f"positions={positions_path.name} designators={designators.name} "
        "coordinate_origin=absolute"
    )


if __name__ == "__main__":
    main()
