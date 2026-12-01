#!/usr/bin/env python3
"""Declaratively apply board outline, footprint placements, and silkscreen labels to a saved .kicad_pcb."""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import sys
import tempfile
import uuid

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import board_description  # noqa: E402
import kicad_footprints_to_library as fp_lib  # noqa: E402
import kicad_sexp  # noqa: E402
import kicad_upgrade  # noqa: E402
import tool_paths  # noqa: E402

if __name__ == "__main__":
    tool_paths.take_argument()

_EDGE_TAGS = frozenset({"gr_line", "gr_rect", "gr_arc", "gr_poly"})


def _fmt(value: float) -> str:
    rounded = round(float(value), 4)
    if rounded == 0.0:
        return "0"
    return f"{rounded:g}"


def _fp_ref(fp: list) -> str:
    ref = kicad_sexp.prop(fp, "Reference")
    if ref:
        return str(ref).strip()
    for txt in kicad_sexp.children(fp, "fp_text"):
        if len(txt) >= 3 and str(txt[1]) == "reference":
            return str(txt[2]).strip()
    return ""


def _swap_layer_name(name: str) -> str:
    if name.startswith("F."):
        return "B." + name[2:]
    if name.startswith("B."):
        return "F." + name[2:]
    return name


def _mirror_local_node(node: list, flip_to_back: bool) -> None:
    """Recursively swap F.*/B.* layers and mirror local Y coordinates inside a footprint child."""
    if not isinstance(node, list) or not node:
        return
    head = str(node[0])
    if head == "layer" and len(node) >= 2:
        node[1] = _swap_layer_name(str(node[1]))
        return
    if head == "layers":
        node[1:] = [_swap_layer_name(str(tok)) for tok in node[1:]]
        return
    if head in ("at", "start", "mid", "end", "center", "xy") and len(node) >= 3:
        try:
            node[2] = _fmt(-float(node[2]))
            if head == "at" and len(node) >= 4 and str(node[3]) != "unlocked":
                node[3] = _fmt(-float(node[3]) % 360.0)
        except ValueError:
            pass
        return
    if head == "effects":
        justify = kicad_sexp.child(node, "justify")
        if flip_to_back:
            if justify is None:
                node.append(["justify", "mirror"])
            elif "mirror" not in justify[1:]:
                justify.append("mirror")
        elif justify is not None:
            justify[1:] = [tok for tok in justify[1:] if tok != "mirror"]
            if len(justify) == 1:
                node.remove(justify)
    for child in node[1:]:
        if isinstance(child, list):
            _mirror_local_node(child, flip_to_back)


def _flip_footprint_side(fp: list, target_layer: str) -> None:
    """Flip a footprint between F.Cu and B.Cu by swapping layers and mirroring local Y coordinates."""
    layer_node = kicad_sexp.child(fp, "layer")
    cur_layer = str(layer_node[1]) if layer_node and len(layer_node) >= 2 else "F.Cu"
    if cur_layer == target_layer:
        return
    flip_to_back = target_layer == "B.Cu"
    if layer_node is not None:
        layer_node[1] = target_layer
    else:
        fp.insert(2, ["layer", target_layer])
    for child in fp[2:]:
        if isinstance(child, list) and child and child[0] not in ("at", "transform", "layer", "model"):
            _mirror_local_node(child, flip_to_back)


def _edge_line(x0: float, y0: float, x1: float, y1: float) -> list:
    return [
        "gr_line",
        ["start", _fmt(x0), _fmt(y0)],
        ["end", _fmt(x1), _fmt(y1)],
        ["stroke", ["width", "0.15"], ["type", "default"]],
        ["layer", "Edge.Cuts"],
        ["uuid", str(uuid.uuid4())],
    ]


def _edge_arc(sx: float, sy: float, mx: float, my: float, ex: float, ey: float) -> list:
    return [
        "gr_arc",
        ["start", _fmt(sx), _fmt(sy)],
        ["mid", _fmt(mx), _fmt(my)],
        ["end", _fmt(ex), _fmt(ey)],
        ["stroke", ["width", "0.15"], ["type", "default"]],
        ["layer", "Edge.Cuts"],
        ["uuid", str(uuid.uuid4())],
    ]


def _build_outline_nodes(spec: dict) -> list[list]:
    if "polygon" in spec:
        pts = [(float(p[0]), float(p[1])) for p in spec["polygon"]]
        if len(pts) < 3:
            raise ValueError("outline.polygon requires at least 3 points")
        return [_edge_line(*pts[i], *pts[(i + 1) % len(pts)]) for i in range(len(pts))]
    x0 = float(spec.get("x", 0.0))
    y0 = float(spec.get("y", 0.0))
    w = float(spec["width"])
    h = float(spec["height"])
    r = float(spec.get("corner_radius", 0.0))
    if w <= 0 or h <= 0 or r < 0 or r * 2 > min(w, h):
        raise ValueError(f"invalid outline dimensions: width={w}, height={h}, corner_radius={r}")
    x1, y1 = x0 + w, y0 + h
    if r == 0.0:
        return [[
            "gr_rect",
            ["start", _fmt(x0), _fmt(y0)],
            ["end", _fmt(x1), _fmt(y1)],
            ["stroke", ["width", "0.15"], ["type", "default"]],
            ["fill", "no"],
            ["layer", "Edge.Cuts"],
            ["uuid", str(uuid.uuid4())],
        ]]
    d = r * (1.0 - math.sqrt(0.5))
    return [
        _edge_line(x0 + r, y0, x1 - r, y0),
        _edge_arc(x1 - r, y0, x1 - d, y0 + d, x1, y0 + r),
        _edge_line(x1, y0 + r, x1, y1 - r),
        _edge_arc(x1, y1 - r, x1 - d, y1 - d, x1 - r, y1),
        _edge_line(x1 - r, y1, x0 + r, y1),
        _edge_arc(x0 + r, y1, x0 + d, y1 - d, x0, y1 - r),
        _edge_line(x0, y1 - r, x0, y0 + r),
        _edge_arc(x0, y0 + r, x0 + d, y0 + d, x0 + r, y0),
    ]


def _update_fp_property(
    fp: list,
    prop_name: str,
    *,
    offset: list | None = None,
    hide: bool | None = None,
    size: list | None = None,
) -> None:
    target = None
    for node in kicad_sexp.children(fp, "property"):
        if len(node) >= 3 and str(node[1]) == prop_name:
            target = node
            break
    if target is None:
        return
    if offset is not None:
        ox, oy = float(offset[0]), float(offset[1])
        orot = float(offset[2]) if len(offset) >= 3 else 0.0
        at_node = kicad_sexp.child(target, "at")
        new_at = ["at", _fmt(ox), _fmt(oy), _fmt(orot)] if orot else ["at", _fmt(ox), _fmt(oy)]
        if at_node is not None:
            at_node[:] = new_at
        else:
            target.insert(3, new_at)
    if hide is not None:
        target[:] = [c for c in target if c != "hide" and not (isinstance(c, list) and c and c[0] == "hide")]
        eff = kicad_sexp.child(target, "effects")
        if eff is not None:
            eff[:] = [c for c in eff if c != "hide" and not (isinstance(c, list) and c and c[0] == "hide")]
        if hide:
            target.append(["hide", "yes"])
    if size is not None:
        h, t = float(size[0]), float(size[1])
        eff = kicad_sexp.child(target, "effects")
        if eff is None:
            eff = ["effects"]
            target.append(eff)
        font = kicad_sexp.child(eff, "font")
        if font is None:
            font = ["font"]
            eff.insert(1, font)
        sz = kicad_sexp.child(font, "size")
        th = kicad_sexp.child(font, "thickness")
        if sz is not None:
            sz[:] = ["size", _fmt(h), _fmt(h)]
        else:
            font.append(["size", _fmt(h), _fmt(h)])
        if th is not None:
            th[:] = ["thickness", _fmt(t)]
        else:
            font.append(["thickness", _fmt(t)])


def _build_gr_text(spec: dict) -> list:
    layer = str(spec.get("layer", "F.SilkS"))
    h = float(spec.get("size", 1.0))
    t = float(spec.get("thickness", 0.15))
    rot = float(spec.get("rotation", 0.0))
    at = ["at", _fmt(float(spec["x"])), _fmt(float(spec["y"])), _fmt(rot)] if rot else ["at", _fmt(float(spec["x"])), _fmt(float(spec["y"]))]
    effects: list = ["effects", ["font", ["size", _fmt(h), _fmt(h)], ["thickness", _fmt(t)]]]
    justify_tokens = [tok for tok in str(spec.get("justify", "")).split() if tok]
    if layer == "B.SilkS" and "mirror" not in justify_tokens:
        justify_tokens.append("mirror")
    if justify_tokens:
        effects.append(["justify", *justify_tokens])
    return ["gr_text", str(spec["text"]), at, ["layer", layer], ["uuid", str(uuid.uuid4())], effects]


def apply_placement_spec(pcb_text: str, spec: dict) -> tuple[str, dict]:
    """Apply outline, footprints, and silkscreen text updates to pcb_text and return (new_text, summary)."""
    root = kicad_sexp.parse(pcb_text)
    if not isinstance(root, list) or not root or root[0] != "kicad_pcb":
        raise ValueError("input is not a valid kicad_pcb file")

    outline_count = 0
    if "outline" in spec and spec["outline"] is not None:
        root[:] = [
            c for c in root
            if not (
                isinstance(c, list) and c and c[0] in _EDGE_TAGS
                and (layer := kicad_sexp.child(c, "layer")) and len(layer) >= 2 and str(layer[1]) == "Edge.Cuts"
            )
        ]
        outline_nodes = _build_outline_nodes(spec["outline"])
        root.extend(outline_nodes)
        outline_count = len(outline_nodes)

    moved = 0
    if "footprints" in spec and spec["footprints"]:
        by_ref = {_fp_ref(fp): fp for fp in kicad_sexp.children(root, "footprint") if _fp_ref(fp)}
        for ref, cfg in spec["footprints"].items():
            fp = by_ref.get(ref)
            if fp is None:
                raise ValueError(f"footprint {ref!r} not found on board")
            if "side" in cfg:
                raw_side = str(cfg["side"]).lower()
                target_layer = "B.Cu" if raw_side in ("back", "b.cu") else "F.Cu"
                _flip_footprint_side(fp, target_layer)
            if "x" in cfg or "y" in cfg or "rotation" in cfg:
                cur_at = kicad_sexp.child(fp, "at")
                nx = float(cfg["x"]) if "x" in cfg else (float(cur_at[1]) if cur_at and len(cur_at) >= 3 else 0.0)
                ny = float(cfg["y"]) if "y" in cfg else (float(cur_at[2]) if cur_at and len(cur_at) >= 3 else 0.0)
                nrot = float(cfg["rotation"]) if "rotation" in cfg else (float(cur_at[3]) if cur_at and len(cur_at) >= 4 else 0.0)
                fp[:] = [c for c in fp if not (isinstance(c, list) and c and c[0] in ("at", "transform"))]
                new_at = ["at", _fmt(nx), _fmt(ny), _fmt(nrot % 360.0)] if (nrot % 360.0) else ["at", _fmt(nx), _fmt(ny)]
                fp.insert(2, new_at)
            _update_fp_property(
                fp, "Reference",
                offset=cfg.get("ref_offset"), hide=cfg.get("ref_hide"), size=cfg.get("ref_size"),
            )
            _update_fp_property(
                fp, "Value",
                offset=cfg.get("value_offset"), hide=cfg.get("value_hide"), size=cfg.get("value_size"),
            )
            moved += 1

    if spec.get("clear_texts"):
        root[:] = [
            c for c in root
            if not (
                isinstance(c, list) and c and c[0] == "gr_text"
                and (layer := kicad_sexp.child(c, "layer")) and len(layer) >= 2 and str(layer[1]) in ("F.SilkS", "B.SilkS")
            )
        ]
    texts_added = 0
    for txt in spec.get("texts") or ():
        root.append(_build_gr_text(txt))
        texts_added += 1

    return fp_lib._format_sexp(root) + "\n", {"outline_items": outline_count, "footprints_updated": moved, "texts_added": texts_added}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", type=pathlib.Path, help="Input/output .kicad_pcb file")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--spec", type=pathlib.Path, help="JSON placement/outline/silkscreen spec file")
    src.add_argument("--stdin", action="store_true", help="Read JSON spec from stdin")
    parser.add_argument("--snapshot", action="store_true", help="Run board_placement_snapshot after applying")
    parser.add_argument("--quality", choices=("basic", "high"), default="basic")
    parser.add_argument("--no-render", action="store_true", help="Skip renders when --snapshot is set")
    board_description.add_argument(parser)
    args = parser.parse_args(argv)

    root = tool_paths.project_root()
    desc = board_description.load(args.board_description, root=root) if args.board_description else board_description.load(root=root)
    board = (args.board or desc.path("pcb")).resolve()

    raw = sys.stdin.read() if args.stdin else args.spec.read_text(encoding="utf-8")
    try:
        spec = json.loads(raw)
        if not isinstance(spec, dict):
            raise ValueError("placement spec must be a JSON object")
        updated, summary = apply_placement_spec(board.read_text(encoding="utf-8"), spec)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix=".place-apply-", dir=board.parent) as tmp:
        staged = pathlib.Path(tmp) / board.name
        staged.write_text(updated, encoding="utf-8")
        kicad_upgrade.upgrade_pcb(staged)
        os.replace(staged, board)
    print(json.dumps({"board": str(board), **summary}))

    if args.snapshot:
        import board_placement_snapshot  # noqa: E402
        snap_args = ["--board", str(board), "--quality", args.quality]
        if args.no_render:
            snap_args.append("--no-render")
        return board_placement_snapshot.main(snap_args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
